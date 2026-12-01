#!/usr/bin/env python3
"""Shared KiCad S-expression canonicalization across guards, views, and board comparators.

Zero `kipy` or GUI imports; Python 3.9 compatible.
"""
from __future__ import annotations

import collections
import math

import kicad_sexp

TOP_LEVEL_HEADERS = ("version", "generator", "generator_version")
FOOTPRINT_HEADER = {"version", "generator", "generator_version"}
_NUMERIC_SEXP_HEADS = frozenset({
    "at", "translate", "rotate", "scale", "start", "mid", "end", "center", "size", "drill", "width", "thickness",
    "roundrect_rratio", "clearance", "solder_mask_margin", "solder_paste_margin",
    "solder_paste_ratio", "thermal_gap", "thermal_bridge_width", "xyz", "xy",
})
_GRAPHIC_HEADS = frozenset({
    "fp_line", "fp_circle", "fp_arc", "fp_rect", "fp_poly",
    "gr_line", "gr_circle", "gr_arc", "gr_rect", "gr_poly",
})
_FILLABLE_GRAPHIC_HEADS = frozenset({"fp_circle", "fp_rect", "fp_poly", "gr_circle", "gr_rect", "gr_poly"})
_KICAD10_SETUP_DEFAULTS = (
    ["allow_soldermask_bridges_in_footprints", "no"],
    ["tenting", ["front", "yes"], ["back", "yes"]],
    ["covering", ["front", "no"], ["back", "no"]],
    ["plugging", ["front", "no"], ["back", "no"]],
    ["capping", "no"],
    ["filling", "no"],
)
_HIDDEN_PROP_DEFAULTS = (
    ["at", "0", "0"],
    ["layer", "F.Fab"],
    ["effects", ["font", ["size", "1", "1"], ["thickness", "0.15"]]],
)


def frozen_sexp(item):
    """Convert nested S-expression lists into immutable hashable tuples."""
    return tuple(frozen_sexp(part) for part in item) if isinstance(item, list) else item


def skip_guard_top_level(item) -> bool:
    """True for non-semantic top-level board declarations safe to ignore in item diffs."""
    return isinstance(item, list) and bool(item) and (
        item[0] in TOP_LEVEL_HEADERS or item[0] == "net" or item == ["embedded_fonts", "no"]
    )


def canonical_num_token(raw):
    """Canonicalize a numeric string token so KiCad 9 '3.0' and KiCad 10/11 '3' compare equal."""
    if not isinstance(raw, str):
        return raw
    try:
        val = float(raw)
    except ValueError:
        return raw
    if not math.isfinite(val):
        return raw
    val = round(val, 6)
    if val == 0.0:
        return "0"
    return f"{val:.6f}".rstrip("0").rstrip(".") or "0"


def _legacy_unfilled_graphic(node, parent_head: str) -> bool:
    return node == ["fill", "none"] and parent_head in _FILLABLE_GRAPHIC_HEADS


def normalize_numeric_tokens(node, parent_head: str = ""):
    """Normalize coordinate and geometry numbers in parsed S-expressions, leaving text and net names untouched."""
    if not isinstance(node, list) or not node:
        return canonical_num_token(node) if parent_head in _NUMERIC_SEXP_HEADS else node
    if _legacy_unfilled_graphic(node, parent_head):
        return ["fill", "no"]
    head = str(node[0])
    return [node[0], *(normalize_numeric_tokens(part, head) for part in node[1:])]


def _is_hidden_property(prop_node: list) -> bool:
    return any(
        part in ("hide", ["hide", "yes"])
        or (isinstance(part, list) and part and part[0] == "effects" and ("hide" in part[1:] or ["hide", "yes"] in part[1:]))
        for part in prop_node[3:]
    )


def _canonicalize_footprint_transform(node: list):
    """Convert KiCad 11 unit-scale `(transform (translate x y) (rotate r) (scale 1 1))` to canonical `(at ...)`."""
    tx = ty = None
    rot = "0"
    for part in node[1:]:
        if not isinstance(part, list) or not part:
            return None
        tag = part[0]
        if tag == "translate" and len(part) == 3:
            tx, ty = canonical_num_token(part[1]), canonical_num_token(part[2])
        elif tag == "rotate" and len(part) == 2:
            rot = canonical_num_token(part[1])
        elif tag == "scale" and len(part) == 3:
            if canonical_num_token(part[1]) != "1" or canonical_num_token(part[2]) != "1":
                return None
        else:
            return None
    if tx is None or ty is None:
        return None
    at_node = kicad_sexp.normalize_angles(["at", tx, ty, rot])
    return [at_node[0], *(canonical_num_token(tok) for tok in at_node[1:])]


def _canonicalize_layers(node: list) -> list:
    entries = []
    for part in node[1:]:
        if isinstance(part, list) and len(part) >= 3:
            entry = part[1:]
            if entry == ["Margin", "user"]:
                continue
            entries.append(entry)
        else:
            entries.append(part)
    return ["layers"] + sorted(entries, key=repr)


def canonicalize_guard_node(node, net_map: dict[str, str], parent_head: str = "", fp_lib: str = ""):
    """Normalize KiCad 6-10 / EasyEDA vs KiCad 11 harmless serialization diffs after angle normalization."""
    if not isinstance(node, list) or not node:
        return canonical_num_token(node) if parent_head in _NUMERIC_SEXP_HEADS else node
    if node == ["fill", "solid"] and parent_head in _FILLABLE_GRAPHIC_HEADS:
        return ["fill", "yes"]
    if _legacy_unfilled_graphic(node, parent_head):
        return ["fill", "no"]
    head = node[0]
    if head == "transform" and parent_head == "footprint":
        as_at = _canonicalize_footprint_transform(node)
        if as_at is not None:
            return as_at
    if head == "net" and len(node) >= 3:
        return ["net", str(node[2])]
    if head == "net" and len(node) == 2 and parent_head in ("zone", "segment", "arc", "via"):
        tok = str(node[1])
        if tok in net_map:
            return ["net", net_map[tok]]
    if head == "layers":
        return _canonicalize_layers(node)
    cur_lib = node[1] if head == "footprint" and len(node) > 1 and isinstance(node[1], str) else fp_lib
    fp_props = {p[1] for p in node[1:] if isinstance(p, list) and len(p) >= 2 and p[0] == "property"} if head == "footprint" else set()
    out = [head]
    hidden = head == "property" and _is_hidden_property(node)
    for idx, part in enumerate(node[1:], start=1):
        if head == "fp_text" and idx == 2 and node[1] == "user" and part == "%R":
            part = "${REFERENCE}"
        if head == "property" and isinstance(part, list) and part and part[0] == "effects":
            if "hide" in part[1:] or ["hide", "yes"] in part[1:]:
                hidden = True
                part = [field for field in part if field not in ("hide", ["hide", "yes"])]
        if head == "property" and part in (["hide", "yes"], "hide"):
            continue
        if isinstance(part, list) and part:
            if part[0] in ("uuid", "tstamp"):
                continue
            if (head == "general" and part == ["legacy_teardrops", "no"]) or (head == "pad" and part == ["remove_unused_layers", "no"]):
                continue
            if head in _GRAPHIC_HEADS:
                if part[0] == "width" and len(part) == 2:
                    out.append(["stroke", ["width", canonical_num_token(part[1])], ["type", "solid"]])
                    continue
                if head in _FILLABLE_GRAPHIC_HEADS and part in (["fill", "no"], ["fill", "none"]):
                    continue
            if head == "footprint":
                if part[0] in FOOTPRINT_HEADER or part[0] == "tedit" or part in (["embedded_fonts", "no"], ["duplicate_pad_numbers_are_jumpers", "no"]):
                    continue
                if part[0] == "fp_text" and len(part) >= 2 and ((part[1] == "reference" and "Reference" in fp_props) or (part[1] == "value" and "Value" in fp_props)):
                    continue
                if part[0] == "property" and len(part) >= 3 and _is_hidden_property(part):
                    if (part[1] in ("Description", "Datasheet") and part[2] == "") or (part[1] == "Footprint" and part[2] == cur_lib):
                        continue
            if head == "setup" and (part == ["zone_defaults"] or part[0] == "pcbplotparams" or part in _KICAD10_SETUP_DEFAULTS):
                continue
        canon = canonicalize_guard_node(part, net_map, str(head), cur_lib)
        if head == "property" and hidden and canon in _HIDDEN_PROP_DEFAULTS:
            continue
        out.append(canon)
    if hidden:
        out.append(["hide", "yes"])
    if head in ("attr", *_GRAPHIC_HEADS) and len(out) > 2:
        out = [head] + sorted(out[1:], key=repr)
    elif head == "fp_text" and len(out) > 3:
        out = out[:3] + sorted(out[3:], key=repr)
    elif head == "footprint" and len(out) > 2:
        out = out[:2] + sorted(out[2:], key=repr)
    return out


def guard_item_frozen(item, net_map: dict[str, str]):
    """Angle-normalize, canonicalize KiCad 6-11 diffs, and freeze one board S-expression item."""
    return frozen_sexp(canonicalize_guard_node(kicad_sexp.normalize_angles(item), net_map))


def board_items(text: str) -> collections.Counter:
    """The board's top-level items in KiCad's file format, order and harmless KiCad 6-11 normalizations ignored."""
    import kicad_rules_geom as rg

    root = kicad_sexp.parse(text)
    if not isinstance(root, list) or not root or root[0] != "kicad_pcb":
        raise ValueError("not a KiCad board")
    net_map = rg.board_net_map(root)
    items: collections.Counter = collections.Counter()
    for item in root[1:]:
        if skip_guard_top_level(item):
            continue
        items[guard_item_frozen(item, net_map)] += 1
    return items


def purchasing_footprint_row(fp: list) -> list:
    """Return canonical purchasing row for one footprint, ignoring KiCad 10/11 boilerplate."""
    lib_id = fp[1] if len(fp) > 1 else None
    fields = sorted(
        (p[1], p[2]) for p in kicad_sexp.children(fp, "property")
        if len(p) >= 3 and not (p[1] == "Description" and p[2] == "")
        and not (p[1] == "Datasheet" and p[2] == "" and _is_hidden_property(p))
        and not (p[1] == "Footprint" and p[2] == lib_id)
    )
    attr = kicad_sexp.child(fp, "attr")
    if attr and len(attr) > 2:
        attr = [attr[0], *sorted(attr[1:], key=repr)]
    pins = sorted((pad[1], pad[2]) for pad in kicad_sexp.children(fp, "pad") if len(pad) > 2)
    return [lib_id, fields, attr, kicad_sexp.child(fp, "layer"), pins]
