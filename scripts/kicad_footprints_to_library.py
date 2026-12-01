#!/usr/bin/env python3
"""Keep the project footprint library identical to the board, and holding nothing else.

Each footprint the board takes from the project library is compared with its library copy
(pads, graphics, attributes, and 3D models); with --apply, a copy that differs is replaced by
the board's footprint, saved as a clean `.kicad_mod` (reference REF**, at the origin,
unrotated, no nets), and a library footprint no board part uses is deleted. Offline: reads a
saved board, writes only .kicad_mod files.
The board and the library's name come from the board's description (scripts/board_description.py);
the library is the folder of that name beside the board.

  python3 scripts/kicad_footprints_to_library.py --board <board.kicad_pcb> --apply
"""
from __future__ import annotations

import argparse
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import board_description  # noqa: E402
import kicad_canon  # noqa: E402
import kicad_sexp as sexp  # noqa: E402
import kicad_upgrade  # noqa: E402
import tool_paths  # noqa: E402

if __name__ == "__main__":
    tool_paths.take_argument()

DESCRIPTION = board_description.load()
LIBRARY = DESCRIPTION.library
LIBRARY_FOLDER = pathlib.PurePosixPath(DESCRIPTION.rel("footprint_library")).name

_BARE_ATOM_RE = re.compile(r"^[A-Za-z0-9_./+\-:*]+$")
_FP_INSTANCE_TAGS = frozenset({"at", "transform", "path", "uuid", "tstamp", "sheetname", "sheetfile", "tedit"})
_PAD_INSTANCE_TAGS = frozenset({"net", "uuid", "tstamp", "pinfunction", "pintype"})


def _fp_ref(fp) -> str:
    ref = sexp.prop(fp, "Reference")
    if ref is not None:
        return str(ref)
    for item in sexp.children(fp, "fp_text"):
        if len(item) >= 3 and item[1] == "reference":
            return str(item[2])
    return ""


def _quote_atom(atom: str, *, force_quote: bool = False) -> str:
    if not force_quote and atom and _BARE_ATOM_RE.match(atom):
        return atom
    escaped = atom.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    return f'"{escaped}"'


def _needs_force_quote(head: str, idx: int, value: str = "") -> bool:
    if head.isdigit():
        return idx == 1 or (idx >= 3 and value != "hide")
    if head == "layers":
        return idx >= 1
    if head == "property":
        return idx in (1, 2)
    if head in ("net", "fp_text"):
        return idx == 2
    return head in (
        "footprint", "layer", "model", "descr", "tags", "pad",
        "generator", "generator_version", "paper", "uuid", "tstamp", "net_name", "gr_text",
    ) and idx == 1


def _format_sexp(node, indent: int = 0) -> str:
    if isinstance(node, str):
        return _quote_atom(node)
    if not node:
        return "()"
    head = str(node[0])
    has_list_child = any(isinstance(c, list) for c in node[1:])
    if not has_list_child:
        parts = [head]
        for idx, child in enumerate(node[1:], 1):
            text = str(child)
            parts.append(_quote_atom(text, force_quote=_needs_force_quote(head, idx, text)))
        return "(" + " ".join(parts) + ")"
    pad = "\t" * indent
    lines = [f"({head}"]
    inline: list[str] = []
    for idx, child in enumerate(node[1:], 1):
        if isinstance(child, list):
            if inline:
                lines[0] += " " + " ".join(inline)
                inline = []
            lines.append(f"{pad}\t{_format_sexp(child, indent + 1)}")
        else:
            text = str(child)
            inline.append(_quote_atom(text, force_quote=_needs_force_quote(head, idx, text)))
    if inline:
        lines[0] += " " + " ".join(inline)
    return "\n".join(lines) + f"\n{pad})"


def _fmt_num(val: float) -> str:
    if abs(val) < 1e-9:
        return "0"
    return f"{round(val, 6):.6f}".rstrip("0").rstrip(".")


def _swap_fb_layer(name: str) -> str:
    if name.startswith("B."):
        return "F." + name[2:]
    if name.startswith("F."):
        return "B." + name[2:]
    return name


def _unflip_node(node, *, fp_rot: float = 0.0, flipped: bool = False):
    """Mirror a B.Cu footprint node back to canonical front-side library space and normalize pad rotations."""
    if not isinstance(node, list) or not node:
        return node
    tag = node[0]
    if tag in ("uuid", "tstamp"):
        return None
    if flipped and tag == "layer" and len(node) >= 2:
        return ["layer", _swap_fb_layer(str(node[1]))]
    if flipped and tag == "layers":
        return ["layers", *(_swap_fb_layer(str(x)) for x in node[1:])]
    if flipped and tag == "justify":
        kept = [x for x in node[1:] if str(x) != "mirror"]
        return ["justify", *kept] if kept else None
    if tag in ("start", "end", "mid", "center", "xy") and len(node) >= 3:
        x, y = float(node[1]), float(node[2])
        return [tag, _fmt_num(x), _fmt_num(-y if flipped else y)]
    if tag == "at" and len(node) >= 3:
        x, y = float(node[1]), float(node[2])
        if len(node) >= 4:
            rot = (float(node[3]) - fp_rot) % 360.0
            if flipped:
                rot = (-rot) % 360.0
            if abs(rot) < 1e-6 or abs(rot - 360.0) < 1e-6:
                return ["at", _fmt_num(x), _fmt_num(-y if flipped else y)]
            return ["at", _fmt_num(x), _fmt_num(-y if flipped else y), _fmt_num(rot)]
        return ["at", _fmt_num(x), _fmt_num(-y if flipped else y)]
    out = [tag]
    for child in node[1:]:
        if isinstance(child, list):
            mapped = _unflip_node(child, fp_rot=fp_rot, flipped=flipped)
            if mapped is not None:
                out.append(mapped)
        else:
            out.append(child)
    return out


def _normalize_pad(pad: list, *, fp_rot: float = 0.0, flipped: bool = False) -> list:
    out = [pad[0], pad[1], pad[2], pad[3]]
    for item in pad[4:]:
        if isinstance(item, list) and item and item[0] in _PAD_INSTANCE_TAGS:
            continue
        mapped = _unflip_node(item, fp_rot=fp_rot, flipped=flipped)
        if mapped is not None:
            out.append(mapped)
    return out


def _normalize_for_library(fp: list, name: str) -> list:
    at_node = sexp.child(fp, "at")
    fp_rot = float(at_node[3]) if at_node and len(at_node) >= 4 else 0.0
    layer_node = sexp.child(fp, "layer")
    flipped = bool(layer_node and len(layer_node) >= 2 and str(layer_node[1]) == "B.Cu")
    out: list = ["footprint", name, ["version", "20241229"], ["generator", "board-graph"]]
    for item in fp[2:]:
        if not isinstance(item, list) or not item:
            continue
        tag = item[0]
        if tag in _FP_INSTANCE_TAGS or tag in ("version", "generator", "generator_version"):
            continue
        if tag == "property" and len(item) >= 3 and item[1] == "Reference":
            mapped = _unflip_node(item, fp_rot=fp_rot, flipped=flipped)
            if mapped is not None:
                mapped[2] = "REF**"
                out.append(mapped)
            continue
        if tag == "fp_text" and len(item) >= 3 and item[1] == "reference":
            mapped = _unflip_node(item, fp_rot=fp_rot, flipped=flipped)
            if mapped is not None:
                mapped[2] = "REF**"
                out.append(mapped)
            continue
        if tag == "pad":
            out.append(_normalize_pad(item, fp_rot=fp_rot, flipped=flipped))
            continue
        mapped = _unflip_node(item, fp_rot=fp_rot, flipped=flipped)
        if mapped is not None:
            out.append(mapped)
    return out


def _models(fp: list) -> list:
    out = []
    for m in sexp.children(fp, "model"):
        fname = str(m[1]) if len(m) >= 2 else ""
        def _xyz(tag: str):
            sub = sexp.child(m, tag)
            xyz = sexp.child(sub, "xyz") if sub else None
            if xyz and len(xyz) >= 4:
                return tuple(round(float(xyz[i]), 4) for i in (1, 2, 3))
            return (0.0, 0.0, 0.0)
        out.append((fname, _xyz("offset"), _xyz("rotate"), _xyz("scale")))
    return out


def _differs(board_fp: list, name: str, lib_path: pathlib.Path) -> bool:
    if not lib_path.is_file():
        return True
    lib_fp = sexp.parse(lib_path.read_text(encoding="utf-8"))
    left = kicad_canon.canonicalize_guard_node(sexp.normalize_angles(_normalize_for_library(board_fp, name)), {})
    right = kicad_canon.canonicalize_guard_node(sexp.normalize_angles(_normalize_for_library(lib_fp, name)), {})
    return left != right or _models(board_fp) != _models(lib_fp)


def source_of(name: str, fps: list):
    return next((fp for fp in fps if name.endswith("__" + _fp_ref(fp))), fps[0])


def main() -> None:
    desc = board_description.load(root=tool_paths.project_root())
    lib_name = desc.library
    lib_folder = pathlib.PurePosixPath(desc.rel("footprint_library")).name
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", type=pathlib.Path, default=desc.path("pcb"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--explain", metavar="REF", help="print why one part's footprint differs from its library copy")
    args = parser.parse_args()
    root = sexp.parse(args.board.resolve().read_text(encoding="utf-8"))
    library = args.board.resolve().parent / lib_folder

    used: dict[str, list] = {}
    for fp in sexp.children(root, "footprint"):
        raw = str(fp[1]) if len(fp) >= 2 else ""
        if ":" in raw:
            lib_nick, item_name = raw.split(":", 1)
        else:
            lib_nick, item_name = "", raw
        if args.explain and _fp_ref(fp) == args.explain:
            lib_path = library / f"{item_name}.kicad_mod"
            print("differs:", _differs(fp, item_name, lib_path))
            return
        if lib_nick == lib_name:
            used.setdefault(item_name, []).append(fp)

    todo = []
    for name, fps in sorted(used.items()):
        lib_path = library / f"{name}.kicad_mod"
        different = [fp for fp in fps if _differs(fp, name, lib_path)]
        if different:
            source = source_of(name, different)
            todo.append((name, source, [_fp_ref(fp) for fp in different]))
    unused = sorted(p for p in library.glob("*.kicad_mod") if p.stem not in used) if library.is_dir() else []

    for name, source, refs in todo:
        print(f"differs: {name} ({', '.join(refs)}); board copy from {_fp_ref(source)}")
    for path in unused:
        print(f"unused: {path.stem}")
    if not args.apply:
        print(f"{len(todo)} to write back, {len(unused)} unused; dry run")
        return

    library.mkdir(parents=True, exist_ok=True)
    for name, source, _ in todo:
        lib_path = library / f"{name}.kicad_mod"
        kicad_upgrade.atomic_write_text(lib_path, _format_sexp(_normalize_for_library(source, name)) + "\n")
    for path in unused:
        path.unlink()
    if todo:
        kicad_upgrade.upgrade_footprint_library(library)
    left = [name for name, fps in sorted(used.items())
            if any(_differs(fp, name, library / f"{name}.kicad_mod") for fp in fps)]
    print(f"wrote back {len(todo)}, deleted {len(unused)}; still differing: {left or 'none'}")
    if left:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
