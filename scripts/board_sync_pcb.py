#!/usr/bin/env python3
"""Sync a KiCad schematic netlist cleanly into a saved PCB offline via kicad-cli and pcbnew."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import board_bom_export  # noqa: E402
import board_description  # noqa: E402
import board_sync_models  # noqa: E402
import kicad_footprints_to_library as fp_lib_mod  # noqa: E402
import kicad_sexp  # noqa: E402
import kicad_upgrade  # noqa: E402
import tool_paths  # noqa: E402

if __name__ == "__main__":
    tool_paths.take_argument()

TOOL_ROOT = tool_paths.TOOL_ROOT
ROOT = tool_paths.project_root()

SYNC_FIELDS = (
    "Value",
    "Manufacturer",
    "Manufacturer Part",
    "MPN",
    "Supplier",
    "Supplier Part",
    "LCSC Part #",
    "Datasheet",
)
STOCK_FP_CANDIDATES = (
    "/usr/share/kicad-nightly/footprints",
    "/usr/share/kicad/footprints",
    "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints",
    "C:/Program Files/KiCad/10.0/share/kicad/footprints",
)


def _stock_fp_root() -> str:
    try:
        sys.path.insert(0, str(TOOL_ROOT / "tools" / "kicad"))
        import kicad_install
        candidate = pathlib.Path(kicad_install.KICAD_SHARE) / "footprints"
        if candidate.is_dir():
            return str(candidate)
    except Exception:
        pass
    return next((p for p in STOCK_FP_CANDIDATES if pathlib.Path(p).is_dir()), STOCK_FP_CANDIDATES[0])


def _sch_symbol_overlay(sch_text: str) -> dict[str, dict]:
    tree = kicad_sexp.parse(sch_text)
    overlay: dict[str, dict] = {}
    for sym in kicad_sexp.children(tree, "symbol"):
        ref = str(kicad_sexp.prop(sym, "Reference") or "").strip()
        if not ref or ref.startswith("#"):
            continue
        fields = {
            name: str(val)
            for name in SYNC_FIELDS
            for val in (kicad_sexp.prop(sym, name),)
            if val is not None and str(val).strip()
        }
        overlay[ref] = {
            "fields": fields,
            "dnp": kicad_sexp.child(sym, "dnp") == ["dnp", "yes"],
            "exclude_from_bom": kicad_sexp.child(sym, "in_bom") == ["in_bom", "no"],
            "exclude_from_sim": kicad_sexp.child(sym, "exclude_from_sim") == ["exclude_from_sim", "yes"],
        }
    return overlay


def _comp_fields(comp: list) -> dict[str, str]:
    fields: dict[str, str] = {}
    fields_node = kicad_sexp.child(comp, "fields")
    if fields_node:
        for item in kicad_sexp.children(fields_node, "field"):
            name_node = kicad_sexp.child(item, "name")
            name = str(name_node[1]) if name_node and len(name_node) > 1 else ""
            val = str(item[-1]) if len(item) >= 3 and isinstance(item[-1], str) else ""
            if name and val:
                fields[name] = val
    for pnode in kicad_sexp.children(comp, "property"):
        name_node = kicad_sexp.child(pnode, "name")
        val_node = kicad_sexp.child(pnode, "value")
        name = str(name_node[1]) if name_node and len(name_node) > 1 else ""
        val = str(val_node[1]) if val_node and len(val_node) > 1 else ""
        if name and val and name not in ("Sheetname", "Sheetfile", "ki_keywords", "ki_fp_filters"):
            fields.setdefault(name, val)
    ds_node = kicad_sexp.child(comp, "datasheet")
    if ds_node and len(ds_node) > 1 and str(ds_node[1]).strip():
        fields.setdefault("Datasheet", str(ds_node[1]).strip())
    return fields


def parse_netlist(netlist_text: str, sch_text: str | None = None) -> dict:
    """Parse KiCad kicadsexpr netlist (with optional schematic property overlay) into components and nets."""
    tree = kicad_sexp.parse(netlist_text)
    overlay = _sch_symbol_overlay(sch_text) if sch_text else {}
    components: list[dict] = []
    comps_node = kicad_sexp.child(tree, "components")
    for comp in kicad_sexp.children(comps_node or [], "comp"):
        ref_node = kicad_sexp.child(comp, "ref")
        val_node = kicad_sexp.child(comp, "value")
        fp_node = kicad_sexp.child(comp, "footprint")
        ref = str(ref_node[1]).strip() if ref_node and len(ref_node) > 1 else ""
        value = str(val_node[1]).strip() if val_node and len(val_node) > 1 else ""
        fp_id = str(fp_node[1]).strip() if fp_node and len(fp_node) > 1 else ""
        if not ref:
            continue
        lib_nick, fp_name = fp_id.split(":", 1) if ":" in fp_id else ("", fp_id)
        fields = _comp_fields(comp)
        ov = overlay.get(ref, {})
        for k, v in ov.get("fields", {}).items():
            fields[k] = v
        if fields.get("Value"):
            value = fields["Value"]
        elif value:
            fields["Value"] = value
        dnp = bool(ov.get("dnp") or kicad_sexp.child(comp, "dnp") is not None)
        ex_bom = bool(ov.get("exclude_from_bom") or kicad_sexp.child(comp, "exclude_from_bom") is not None)
        ex_sim = bool(ov.get("exclude_from_sim") or kicad_sexp.child(comp, "exclude_from_sim") is not None)
        if not dnp and not ex_bom and fields.get("Supplier Part") and not fields.get("LCSC Part #"):
            fields["LCSC Part #"] = fields["Supplier Part"]
        components.append({
            "ref": ref,
            "value": value,
            "footprint": fp_id,
            "lib_nick": lib_nick,
            "fp_name": fp_name,
            "fields": fields,
            "dnp": dnp,
            "exclude_from_bom": ex_bom,
            "exclude_from_sim": ex_sim,
        })

    nets: dict[str, list[list[str]]] = {}
    nets_node = kicad_sexp.child(tree, "nets")
    for net in kicad_sexp.children(nets_node or [], "net"):
        name_node = kicad_sexp.child(net, "name")
        net_name = str(name_node[1]) if name_node and len(name_node) > 1 else ""
        if not net_name:
            continue
        nodes: list[list[str]] = []
        for nd in kicad_sexp.children(net, "node"):
            n_ref = kicad_sexp.child(nd, "ref")
            n_pin = kicad_sexp.child(nd, "pin")
            if n_ref and len(n_ref) > 1 and n_pin and len(n_pin) > 1:
                nodes.append([str(n_ref[1]), str(n_pin[1])])
        nets[net_name] = nodes
    return {"components": components, "nets": nets}


def parse_fp_lib_table(
    table_path: pathlib.Path,
    board_dir: pathlib.Path,
    default_lib: tuple[str, pathlib.Path] | None = None,
) -> dict[str, pathlib.Path]:
    """Resolve footprint library nicknames to directories from `fp-lib-table`."""
    stock_root = _stock_fp_root()
    libs: dict[str, pathlib.Path] = {}
    if table_path.is_file():
        tree = kicad_sexp.parse(table_path.read_text(encoding="utf-8"))
        for entry in kicad_sexp.children(tree, "lib"):
            n_node = kicad_sexp.child(entry, "name")
            u_node = kicad_sexp.child(entry, "uri")
            if not n_node or len(n_node) < 2 or not u_node or len(u_node) < 2:
                continue
            raw_uri = str(u_node[1]).replace("${KIPRJMOD}", str(board_dir))
            for var in ("${KICAD11_FOOTPRINT_DIR}", "${KICAD10_FOOTPRINT_DIR}", "${KICAD9_FOOTPRINT_DIR}"):
                raw_uri = raw_uri.replace(var, stock_root)
            libs[str(n_node[1])] = pathlib.Path(os.path.expandvars(raw_uri)).expanduser().resolve()
    if default_lib and default_lib[0] not in libs:
        libs[default_lib[0]] = default_lib[1].resolve()
    return libs


def _project_copper_layers(pcb_path: pathlib.Path) -> int | None:
    """Return stackup copper_layer_count from sibling `.kicad_pro` when >= 2, else None."""
    pro_path = pcb_path.with_suffix(".kicad_pro")
    if not pro_path.is_file():
        return None
    try:
        data = json.loads(pro_path.read_text(encoding="utf-8"))
        count = int(data["board"]["design_settings"]["stackup"]["copper_layer_count"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return count if count >= 2 else None


def _empty_board_tree(copper_layers: int | None) -> list:
    count = int(copper_layers) if copper_layers and int(copper_layers) >= 2 else 2
    layers: list = ["layers", ["0", "F.Cu", "signal"]]
    for idx in range(1, count - 1):
        layers.append([str(idx), f"In{idx}.Cu", "signal"])
    layers.extend([
        ["31", "B.Cu", "signal"],
        ["32", "B.Adhes", "user", "B.Adhesive"],
        ["33", "F.Adhes", "user", "F.Adhesive"],
        ["34", "B.Paste", "user"],
        ["35", "F.Paste", "user"],
        ["36", "B.SilkS", "user", "B.Silkscreen"],
        ["37", "F.SilkS", "user", "F.Silkscreen"],
        ["38", "B.Mask", "user"],
        ["39", "F.Mask", "user"],
        ["44", "Edge.Cuts", "user"],
        ["46", "B.CrtYd", "user", "B.Courtyard"],
        ["47", "F.CrtYd", "user", "F.Courtyard"],
        ["48", "B.Fab", "user"],
        ["49", "F.Fab", "user"],
    ])
    return [
        "kicad_pcb",
        ["version", "20241229"],
        ["generator", "board-graph"],
        ["general", ["thickness", "1.6"]],
        ["paper", "A4"],
        layers,
        ["setup", ["pad_to_mask_clearance", "0"]],
        ["net", "0", ""],
    ]


def _fp_ref(fp: list) -> str:
    ref = kicad_sexp.prop(fp, "Reference")
    if ref is not None:
        return str(ref)
    for item in kicad_sexp.children(fp, "fp_text"):
        if len(item) >= 3 and item[1] == "reference":
            return str(item[2])
    return ""


def _set_fp_property(fp: list, name: str, value: str, *, fab_layer: str, hidden: bool) -> None:
    for item in kicad_sexp.children(fp, "property"):
        if len(item) >= 3 and item[1] == name:
            item[2] = value
            if hidden:
                if kicad_sexp.child(item, "hide") is None:
                    item.append(["hide", "yes"])
                ly = kicad_sexp.child(item, "layer")
                if ly and len(ly) >= 2:
                    ly[1] = fab_layer
            return
    prop: list = ["property", name, value, ["at", "0", "0", "0"], ["layer", fab_layer]]
    if hidden:
        prop.append(["hide", "yes"])
    prop.append(["effects", ["font", ["size", "1", "1"], ["thickness", "0.15"]]])
    fp.append(prop)


def _default_mount_type(fp: list) -> str:
    for pad in kicad_sexp.children(fp, "pad"):
        if len(pad) >= 3 and str(pad[2]) in ("thru_hole", "np_thru_hole"):
            return "through_hole"
    return "smd"


def _sync_fp_attrs(fp: list, *, dnp: bool, exclude_from_bom: bool, exclude_from_sim: bool = False) -> None:
    attr = kicad_sexp.child(fp, "attr")
    if attr is None:
        if not (dnp or exclude_from_bom or exclude_from_sim):
            return
        attr = ["attr", _default_mount_type(fp)]
        fp.append(attr)
    tokens = [t for t in attr[1:] if t not in ("dnp", "exclude_from_bom", "exclude_from_sim")]
    if exclude_from_bom:
        tokens.append("exclude_from_bom")
    if exclude_from_sim:
        tokens.append("exclude_from_sim")
    if dnp:
        tokens.append("dnp")
    attr[1:] = tokens


def _sync_pcb_sexp(spec: dict) -> dict:
    pcb_file = pathlib.Path(spec["pcb_path"])
    root = kicad_sexp.parse(pcb_file.read_text(encoding="utf-8")) if pcb_file.is_file() else _empty_board_tree(spec.get("copper_layers"))
    net_ids: dict[str, int] = {}
    max_net = 0
    for net in kicad_sexp.children(root, "net"):
        if len(net) >= 3:
            nid = int(net[1])
            net_ids[str(net[2])] = nid
            max_net = max(max_net, nid)
    insert_at = next((i for i, c in enumerate(root) if isinstance(c, list) and c and c[0] == "footprint"), len(root))
    for net_name in spec["nets"]:
        if net_name not in net_ids:
            max_net += 1
            net_ids[net_name] = max_net
            root.insert(insert_at, ["net", str(max_net), net_name])
            insert_at += 1

    pad_net = {(ref, str(pin)): net_name for net_name, pairs in spec["nets"].items() for ref, pin in pairs}
    lib_dirs = spec["lib_dirs"]
    existing_by_ref = {_fp_ref(fp): fp for fp in kicad_sexp.children(root, "footprint") if _fp_ref(fp)}
    stock_root = None
    added = updated = 0
    for idx, comp in enumerate(spec["components"]):
        ref, nick, fp_name = comp["ref"], comp["lib_nick"], comp["fp_name"]
        existing = existing_by_ref.get(ref)
        existing_id = str(existing[1]) if existing and len(existing) >= 2 else ""
        if existing is None or spec["replace_footprints"] or existing_id != comp["footprint"]:
            lib_dir = lib_dirs.get(nick)
            if not lib_dir and nick:
                if stock_root is None:
                    stock_root = pathlib.Path(_stock_fp_root())
                stock_lib = stock_root / f"{nick}.pretty"
                if stock_lib.is_dir():
                    lib_dir = stock_lib
            elif not lib_dir:
                lib_dir = next(iter(lib_dirs.values()), None)
            if not lib_dir:
                raise RuntimeError(f"{ref}: footprint library {nick!r} not in fp-lib-table")
            mod_path = pathlib.Path(lib_dir) / f"{fp_name}.kicad_mod"
            if not mod_path.is_file():
                raise RuntimeError(f"{ref}: footprint {comp['footprint']!r} not found in {lib_dir}")
            raw_fp = kicad_sexp.parse(mod_path.read_text(encoding="utf-8"))
            fp: list = ["footprint", comp["footprint"] or fp_name]
            for child in raw_fp[2:]:
                if isinstance(child, list) and child and child[0] in ("version", "generator", "generator_version"):
                    continue
                fp.append(child)
            if existing is not None:
                for tag in ("layer", "transform", "at"):
                    old = next(iter(kicad_sexp.children(existing, tag)), None)
                    if old is not None:
                        drop = {tag, "at"} if tag == "transform" else {tag}
                        fp = [c for c in fp if not (isinstance(c, list) and c and c[0] in drop)]
                        fp.insert(2, old)
                old_models = kicad_sexp.children(existing, "model")
                if old_models:
                    fp = [c for c in fp if not (isinstance(c, list) and c and c[0] == "model")]
                    fp.extend(old_models)
                root[root.index(existing)] = fp
                updated += 1
            else:
                fp = [c for c in fp if not (isinstance(c, list) and c and c[0] == "at")]
                fp.insert(2, ["at", f"{100.0 + (idx % 4) * 25.0:g}", f"{100.0 + (idx // 4) * 25.0:g}"])
                root.append(fp)
                added += 1
            existing_by_ref[ref] = fp
        else:
            fp = existing
            updated += 1
        if comp["footprint"]:
            fp[1] = comp["footprint"]
        layer_node = kicad_sexp.child(fp, "layer")
        fab_layer = "B.Fab" if (layer_node and len(layer_node) >= 2 and str(layer_node[1]) == "B.Cu") else "F.Fab"
        _set_fp_property(fp, "Reference", ref, fab_layer=fab_layer, hidden=False)
        _set_fp_property(fp, "Value", comp["value"], fab_layer=fab_layer, hidden=False)
        for k, v in comp["fields"].items():
            if k not in ("Reference", "Value"):
                _set_fp_property(fp, k, v, fab_layer=fab_layer, hidden=True)
        supplier = comp["fields"].get("Supplier Part")
        if "LCSC Part #" not in comp["fields"]:
            if supplier:
                _set_fp_property(fp, "LCSC Part #", supplier, fab_layer=fab_layer, hidden=True)
            else:
                fp[:] = [c for c in fp if not (isinstance(c, list) and len(c) >= 3 and c[0] == "property" and c[1] == "LCSC Part #")]
        _sync_fp_attrs(
            fp,
            dnp=bool(comp["dnp"]),
            exclude_from_bom=bool(comp["exclude_from_bom"]),
            exclude_from_sim=bool(comp.get("exclude_from_sim")),
        )
        for pad in kicad_sexp.children(fp, "pad"):
            pad[:] = [c for c in pad if not (isinstance(c, list) and c and c[0] == "net")]
            target = pad_net.get((ref, str(pad[1])))
            if target and target in net_ids:
                pad.append(["net", str(net_ids[target]), target])
    if spec["prune"]:
        keep = {c["ref"] for c in spec["components"]}
        root[:] = [c for c in root if not (isinstance(c, list) and c and c[0] == "footprint" and _fp_ref(c) not in keep)]
    pcb_file.parent.mkdir(parents=True, exist_ok=True)
    pcb_file.write_text(fp_lib_mod._format_sexp(root) + "\n", encoding="utf-8")
    return {"added": added, "updated": updated, "nets": len(spec["nets"])}


def _ensure_fp_lib_table(table: pathlib.Path, fp_lib: pathlib.Path) -> None:
    if table.is_file():
        return
    table.parent.mkdir(parents=True, exist_ok=True)
    text = (
        "(fp_lib_table\n"
        "  (version 7)\n"
        f"  (lib (name \"{fp_lib.stem}\")(type \"KiCad\")(uri \"${{KIPRJMOD}}/{fp_lib.name}\")(options \"\")(descr \"Project footprints\"))\n"
        ")\n"
    )
    table.write_text(text, encoding="utf-8")


def _stage_schematic(schematic: pathlib.Path, workspace: pathlib.Path) -> pathlib.Path:
    """Copy the selected schematic and keep relative sheet paths intact for KiCad."""
    pending = [schematic]
    staged = set()
    while pending:
        source = pending.pop()
        if source in staged:
            continue
        staged.add(source)
        target = workspace.joinpath(*source.parts[1:])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        tree = kicad_sexp.parse(target.read_text(encoding="utf-8"))
        for sheet in kicad_sexp.children(tree, "sheet"):
            filename = kicad_sexp.prop(sheet, "Sheetfile") or kicad_sexp.prop(sheet, "Sheet file")
            if not filename:
                continue
            base = schematic.parent if filename.startswith("${KIPRJMOD}/") else source.parent
            relative = pathlib.Path(filename.removeprefix("${KIPRJMOD}/"))
            if not relative.is_absolute():
                pending.append(pathlib.Path(os.path.abspath(base / relative)))
    return workspace.joinpath(*schematic.parts[1:])


def _check_schematic_parity(root: pathlib.Path, invoke_cli: pathlib.Path, pcb: pathlib.Path) -> dict:
    if not pcb.with_suffix(".kicad_sch").is_file():
        return {"parity_status": "error", "parity_error": "missing schematic for the staged PCB"}
    with tempfile.TemporaryDirectory() as tmp:
        out_json = pathlib.Path(tmp) / "drc-parity.json"
        cmd = [
            sys.executable, "-B", str(invoke_cli),
            "pcb", "drc", "--format", "json", "--severity-all", "--schematic-parity",
            "--output", str(out_json), str(pcb),
        ]
        try:
            done = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, check=False)
            if done.returncode != 0:
                detail = done.stderr.strip() or done.stdout.strip()
                raise RuntimeError(f"kicad-cli exited with code {done.returncode}" + (f": {detail}" if detail else ""))
            for message in ("Failed to fetch schematic netlist for parity tests",
                            "Schematic parity tests require a fully annotated schematic"):
                if message in done.stderr or message in done.stdout:
                    raise RuntimeError(message)
            if not out_json.is_file():
                raise RuntimeError("kicad-cli did not write the schematic parity JSON report")
            report = json.loads(out_json.read_text(encoding="utf-8"))
            findings = report.get("schematic_parity") if isinstance(report, dict) else None
            if not isinstance(findings, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("items", []), list) for item in findings
            ):
                raise ValueError("expected a schematic_parity list of findings in the JSON report")
        except (OSError, ValueError, RuntimeError) as error:
            return {"parity_status": "error", "parity_error": str(error)}
    mismatches: list[str] = []
    for item in findings:
        desc = str(item.get("description") or item.get("type") or "schematic parity mismatch").strip()
        where = "; ".join(
            str(part.get("description") or "").strip()
            for part in item.get("items", [])
            if isinstance(part, dict) and part.get("description")
        )
        mismatches.append(f"{desc} ({where})" if where else desc)
    return {"parity_status": "mismatches" if mismatches else "ok", "parity_mismatches": mismatches}


def _localize_stock_footprints(
    parsed: dict,
    sch_text: str,
    libs: dict[str, pathlib.Path],
    fp_lib: pathlib.Path,
    stage: pathlib.Path,
) -> tuple[str, dict[pathlib.Path, pathlib.Path], list[str]]:
    """Copy referenced stock footprints into a staged `.pretty`, upgrade them, and rewrite schematic refs."""
    stock_root = pathlib.Path(_stock_fp_root())
    staged_pretty = stage / fp_lib.name
    staged_pretty.mkdir(parents=True, exist_ok=True)
    if fp_lib.is_dir():
        for existing_mod in fp_lib.glob("*.kicad_mod"):
            shutil.copyfile(existing_mod, staged_pretty / existing_mod.name)
    localized_mods: dict[pathlib.Path, pathlib.Path] = {}
    rewrites: dict[str, str] = {}
    for comp in parsed["components"]:
        nick, fp_name = comp["lib_nick"], comp["fp_name"]
        if not nick or nick == fp_lib.stem:
            continue
        src_dir = libs.get(nick)
        if not src_dir:
            candidate = stock_root / f"{nick}.pretty"
            if candidate.is_dir():
                src_dir = candidate
        if not src_dir:
            continue
        mod_src = pathlib.Path(src_dir) / f"{fp_name}.kicad_mod"
        if not mod_src.is_file():
            continue
        mod_dst = staged_pretty / f"{fp_name}.kicad_mod"
        shutil.copyfile(mod_src, mod_dst)
        localized_mods[mod_dst] = fp_lib / f"{fp_name}.kicad_mod"
        old_id = comp["footprint"]
        new_id = f"{fp_lib.stem}:{fp_name}"
        rewrites[old_id] = new_id
        comp["footprint"] = new_id
        comp["lib_nick"] = fp_lib.stem
    if localized_mods:
        kicad_upgrade.upgrade_footprint_library(staged_pretty)
        libs[fp_lib.stem] = staged_pretty
        for old_id, new_id in rewrites.items():
            sch_text = sch_text.replace(f'"{old_id}"', f'"{new_id}"')
    return sch_text, localized_mods, sorted(rewrites.values())


def _publish_staged(moves: list[tuple[pathlib.Path, pathlib.Path]]) -> None:
    """Publish staged files atomically with best-effort rollback on OSError."""
    backups: list[tuple[pathlib.Path, bytes | None]] = []
    try:
        for src, dst in moves:
            dst.parent.mkdir(parents=True, exist_ok=True)
            backups.append((dst, dst.read_bytes() if dst.is_file() else None))
            os.replace(src, dst)
    except OSError:
        for dst, prev in reversed(backups):
            if prev is None:
                dst.unlink(missing_ok=True)
            else:
                kicad_upgrade.atomic_write_bytes(dst, prev)
        raise


def sync_pcb(
    root: pathlib.Path,
    *,
    sch_path: pathlib.Path | None = None,
    pcb_path: pathlib.Path | None = None,
    replace_footprints: bool = False,
    prune: bool = False,
    export_bom: bool = False,
    check_parity: bool = True,
    localize_stock: bool = False,
    board_description_path: pathlib.Path | None = None,
) -> dict:
    """Export schematic netlist via kicad-cli and sync footprints, fields, and nets into PCB offline."""
    desc = board_description.load(board_description_path, root=root) if board_description_path else board_description.load(root=root)
    sch = (sch_path or desc.path("schematic")).resolve()
    pcb = (pcb_path or desc.path("pcb")).resolve()
    table = desc.path("footprint_table").resolve()
    fp_lib = desc.path("footprint_library").resolve()
    invoke_cli = TOOL_ROOT / "tools" / "kicad" / "invoke_kicad_cli.py"
    if not invoke_cli.is_file():
        raise RuntimeError(f"missing {invoke_cli}")

    pcb.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        stage = pathlib.Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".sync-pcb-", dir=pcb.parent)))
        new_table = not table.is_file()
        table_source = table
        if new_table:
            table.parent.mkdir(parents=True, exist_ok=True)
            table_stage = stage if table.parent == pcb.parent else pathlib.Path(stack.enter_context(
                tempfile.TemporaryDirectory(prefix=".sync-pcb-", dir=table.parent)))
            table_source = table_stage / table.name
            _ensure_fp_lib_table(table_source, fp_lib)

        net_file = stage / "netlist.net"
        cli_cmd = [sys.executable, "-B", str(invoke_cli), "sch", "export", "netlist", "--format", "kicadsexpr", "--output", str(net_file), str(sch)]
        cli_done = subprocess.run(cli_cmd, cwd=str(root), capture_output=True, text=True, check=False)
        if cli_done.returncode != 0 or not net_file.is_file():
            raise RuntimeError(cli_done.stderr.strip() or cli_done.stdout.strip() or "netlist export failed")
        sch_text = sch.read_text(encoding="utf-8")
        parsed = parse_netlist(net_file.read_text(encoding="utf-8"), sch_text)
        libs = parse_fp_lib_table(table_source, pcb.parent, default_lib=(fp_lib.stem, fp_lib))
        localized_mods: dict[pathlib.Path, pathlib.Path] = {}
        localized_ids: list[str] = []
        effective_sch = sch
        if localize_stock:
            new_sch_text, localized_mods, localized_ids = _localize_stock_footprints(parsed, sch_text, libs, fp_lib, stage)
            if localized_mods:
                sch_stage = stage if sch.parent == pcb.parent else pathlib.Path(stack.enter_context(
                    tempfile.TemporaryDirectory(prefix=".sync-pcb-", dir=sch.parent)))
                effective_sch = sch_stage / sch.name
                effective_sch.write_text(new_sch_text, encoding="utf-8")

        staged_pcb = stage / pcb.name
        if check_parity:
            # KiCad CLI derives the schematic path from the board filename.
            staged_sch = _stage_schematic(effective_sch, stage / "parity")
            staged_pcb = staged_sch.with_suffix(".kicad_pcb")
            for suffix in (".kicad_pro", ".kicad_dru"):
                companion = pcb.with_suffix(suffix)
                if companion.is_file():
                    shutil.copyfile(companion, staged_pcb.with_suffix(suffix))
            shutil.copyfile(table_source, staged_pcb.parent / "fp-lib-table")
            if localized_mods:
                parity_pretty = staged_pcb.parent / fp_lib.name
                shutil.copytree(libs[fp_lib.stem], parity_pretty, dirs_exist_ok=True)
        if pcb.is_file():
            shutil.copy2(pcb, staged_pcb)
        spec = {
            "pcb_path": str(staged_pcb),
            "copper_layers": _project_copper_layers(pcb),
            "components": parsed["components"],
            "nets": parsed["nets"],
            "lib_dirs": {k: str(v) for k, v in libs.items()},
            "replace_footprints": replace_footprints or bool(localized_mods),
            "prune": prune,
        }
        summary = _sync_pcb_sexp(spec)
        if localized_ids:
            summary["localized_footprints"] = localized_ids
        kicad_upgrade.upgrade_pcb(staged_pcb)
        if check_parity:
            summary.update(_check_schematic_parity(root, invoke_cli, staged_pcb))
            if summary["parity_status"] != "ok":
                return summary
        else:
            summary["parity_status"] = "skipped"

        staged_bom: pathlib.Path | None = None
        bom_target: pathlib.Path | None = None
        if export_bom:
            bom_target = desc.path("bom_export").resolve()
            bom_target.parent.mkdir(parents=True, exist_ok=True)
            bom_stage = stage if bom_target.parent == pcb.parent else pathlib.Path(stack.enter_context(
                tempfile.TemporaryDirectory(prefix=".sync-pcb-", dir=bom_target.parent)))
            staged_bom = bom_stage / bom_target.name
            bom = board_bom_export.export_bom(
                root,
                out=staged_bom,
                check_pcb=True,
                sch_path=effective_sch,
                pcb_path=staged_pcb,
                board_description_path=board_description_path,
            )
            summary["bom"] = {"fitted_components": bom["fitted_components"], "pcb_mismatches": bom["pcb_mismatches"]}
            if bom["pcb_mismatches"]:
                return summary

        moves: list[tuple[pathlib.Path, pathlib.Path]] = []
        for src_mod, dst_mod in localized_mods.items():
            moves.append((src_mod, dst_mod))
        if new_table:
            moves.append((table_source, table))
        if effective_sch != sch:
            moves.append((effective_sch, sch))
        moves.append((staged_pcb, pcb))
        if staged_bom is not None:
            moves.append((staged_bom, bom_target))
        _publish_staged(moves)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sch", type=pathlib.Path, help="Input .kicad_sch file")
    parser.add_argument("--board", type=pathlib.Path, help="Output .kicad_pcb file")
    parser.add_argument("--replace-footprints", action="store_true", help="Reload matching footprints from library")
    parser.add_argument("--prune", action="store_true", help="Remove PCB footprints absent from schematic")
    parser.add_argument("--export-bom", action="store_true", help="Also run board-graph export-bom --check-pcb")
    parser.add_argument("--localize-stock", action="store_true", help="Copy referenced stock footprints into project .pretty and update schematic refs")
    parser.add_argument("--no-parity-check", action="store_true", help="Skip the KiCad schematic-parity check before publishing")
    parser.add_argument("--json", action="store_true", help="Print JSON summary")
    board_description.add_argument(parser)
    args = parser.parse_args(argv)

    try:
        summary = sync_pcb(
            ROOT,
            sch_path=args.sch,
            pcb_path=args.board,
            replace_footprints=args.replace_footprints,
            prune=args.prune,
            export_bom=args.export_bom,
            check_parity=not args.no_parity_check,
            localize_stock=args.localize_stock,
            board_description_path=args.board_description,
        )
    except (OSError, ValueError, RuntimeError) as error:
        print(f"board-graph sync-pcb: {error}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        if summary["parity_status"] in ("ok", "skipped"):
            print(f"synced PCB: added={summary['added']} updated={summary['updated']} nets={summary['nets']}")
        for item in summary.get("parity_mismatches", []):
            print(f"parity mismatch: {item}", file=sys.stderr)
    if summary["parity_status"] == "error":
        print(f"parity error: {summary['parity_error']}", file=sys.stderr)
    return 1 if summary["parity_status"] in ("error", "mismatches") or summary.get("bom", {}).get("pcb_mismatches") else 0


if __name__ == "__main__":
    raise SystemExit(main())
