#!/usr/bin/env python3
"""Import, upgrade, sanitize, and transactionally publish EasyEDA symbols, footprints, and 3D models by LCSC code."""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Iterator

import board_description
import board_space
import kicad_footprints_to_library as fp_fmt
import kicad_sexp
import kicad_upgrade
import tool_paths
from board_sync_models import _find_top_level_spans

SYMBOL_HEADER = '(kicad_symbol_lib\n  (version 20231120)\n  (generator "board-graph")\n)\n'
ATOM = r'"(?:\\.|[^"\\])*"|[^\s()]+'
FOOTPRINT_VALUE = re.compile(rf'\(property\s+(?:"Footprint"|Footprint)\s+({ATOM})')
MODEL_PATH = re.compile(rf"\(model\s+({ATOM})")
_FP_GRAPHIC_TAGS = frozenset({"fp_line", "fp_arc", "fp_rect", "fp_circle", "fp_poly"})
_MIN_MODEL_HEIGHT_MM = 0.05


def _find_converter() -> str:
    if exe := shutil.which("easyeda2kicad"):
        return exe
    for python in (sys.executable, os.environ.get("KICAD_IPC_PYTHON")):
        if python and (exe := shutil.which("easyeda2kicad", path=str(pathlib.Path(python).parent))):
            return exe
    raise ValueError("easyeda2kicad is missing. Install it with python -m pip install easyeda2kicad==1.0.1")


def _converter_version() -> str:
    try:
        return importlib.metadata.version("easyeda2kicad")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _form(text: str, *tags: str) -> list:
    tree = kicad_sexp.parse(text)
    if not isinstance(tree, list) or not tree or tree[0] not in tags:
        raise ValueError(f"expected {' or '.join(tags)}")
    return tree


def _blocks(text: str, tag: str) -> Iterator[tuple[int, int, list]]:
    """Read top-level blocks with spans so edits preserve original KiCad quoting."""
    for start, end in _find_top_level_spans(text, tag):
        yield start, end, kicad_sexp.parse(text[start:end])


def _insert_block(text: str, block: str) -> str:
    close = text.rindex(")")
    return text[:close].rstrip() + "\n  " + block + "\n" + text[close:]


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _replace_value(block: str, pattern: re.Pattern, value: str) -> str:
    match = pattern.match(block)
    if match is None:
        raise ValueError(f"missing value in {block.splitlines()[0]}")
    return block[:match.start(1)] + _quote(value) + block[match.end(1):]


def _symbol_with_footprint(symbol_text: str, footprint_id: str) -> str:
    for start, end, prop in _blocks(symbol_text, "property"):
        if prop[1:2] == ["Footprint"]:
            block = _replace_value(symbol_text[start:end], FOOTPRINT_VALUE, footprint_id)
            return symbol_text[:start] + block + symbol_text[end:]
    block = f'(property "Footprint" {_quote(footprint_id)} (at 0 0 0) (effects (font (size 1.27 1.27)) hide))'
    return _insert_block(symbol_text, block)


def _merge_symbol_text(base_text: str, symbol_text: str, name: str, overwrite: bool, label: str) -> str:
    _form(base_text, "kicad_symbol_lib")
    for start, end, symbol in _blocks(base_text, "symbol"):
        if symbol[1:2] == [name]:
            if symbol == kicad_sexp.parse(symbol_text):
                return base_text
            if not overwrite:
                raise ValueError(f"{label}: symbol {name!r} already exists with different content. Use --overwrite to replace it")
            return base_text[:start] + symbol_text + base_text[end:]
    return _insert_block(base_text, symbol_text)


def _library_table_text(base_text: str, tag: str, library: pathlib.Path, project_dir: pathlib.Path) -> str:
    _form(base_text, tag)
    uri = "${KIPRJMOD}/" + library.relative_to(project_dir).as_posix()
    entry = f'(lib (name {_quote(library.stem)})(type "KiCad")(uri {_quote(uri)})(options "")(descr ""))'
    for start, end, lib in _blocks(base_text, "lib"):
        if kicad_sexp.child(lib, "name") == ["name", library.stem]:
            if kicad_sexp.child(lib, "uri") == ["uri", uri] and kicad_sexp.child(lib, "type") == ["type", "KiCad"]:
                return base_text
            return base_text[:start] + entry + base_text[end:]
    return _insert_block(base_text, entry)


def _pins(symbol: list) -> list[dict[str, str]]:
    pins = []
    for unit in [symbol, *kicad_sexp.children(symbol, "symbol")]:
        for pin in kicad_sexp.children(unit, "pin"):
            number, name = kicad_sexp.child(pin, "number"), kicad_sexp.child(pin, "name")
            if not number or len(number) < 2 or not name or len(name) < 2:
                raise ValueError("EasyEDA generated a pin without a number or name")
            pins.append({"number": number[1], "name": name[1]})
    return pins


def _choose_model(folder: pathlib.Path, reference: str) -> pathlib.Path | None:
    models = sorted(p for p in folder.glob("*") if p.is_file() and p.suffix.lower() in (".step", ".stp", ".wrl"))
    stem = pathlib.PureWindowsPath(reference).stem
    matching = [p for p in models if p.stem == stem]
    for suffix in (".step", ".stp", ".wrl"):
        candidates = [p for p in (matching or models) if p.suffix.lower() == suffix]
        if len(candidates) > 1:
            raise ValueError(f"multiple {suffix} files in EasyEDA output")
        if candidates:
            return candidates[0]
    return None


def _validate_model(model: pathlib.Path | None) -> tuple[pathlib.Path | None, str, float | None, list[str]]:
    if model is None:
        return None, "missing", None, ["No 3D STEP model in EasyEDA output; build or attach one in Models with make-step."]
    if model.suffix.lower() == ".wrl":
        return None, "rejected_wrl_only", None, [f"EasyEDA only provided VRML ({model.name}); rejected so Models builds a verified STEP with make-step."]
    try:
        measured = board_space.model_height(model, scale=(1, 1, 1), rotate=(0, 0, 0), offset=(0, 0, 0))
    except (OSError, ValueError):
        measured = None
    top = measured.get("body_top_mm") if isinstance(measured, dict) else None
    if top is None or top <= _MIN_MODEL_HEIGHT_MM:
        return None, "rejected_flat_or_unmeasurable", top, [
            f"EasyEDA STEP {model.name} measured {top} mm (<= {_MIN_MODEL_HEIGHT_MM} mm); rejected so Models builds a verified STEP with make-step."
        ]
    return model, "ok", round(float(top), 2), []


def _sanitize_footprint_tree(tree: list) -> tuple[list[str], list[str]]:
    """Sanitize known EasyEDA footprint hazards in place and return (sanitizations, warnings)."""
    sanitizations: list[str] = []
    warnings: list[str] = []
    edge_moved = 0
    pegs_converted = 0
    for item in tree[2:]:
        if not isinstance(item, list) or not item:
            continue
        tag = str(item[0])
        if tag in _FP_GRAPHIC_TAGS:
            layer = kicad_sexp.child(item, "layer")
            if layer and len(layer) >= 2 and str(layer[1]) == "Edge.Cuts":
                layer[1] = "F.Fab"
                edge_moved += 1
        elif tag == "pad" and len(item) >= 4 and str(item[2]) == "thru_hole":
            pad_num = str(item[1]).strip()
            sz = kicad_sexp.child(item, "size")
            dr = kicad_sexp.child(item, "drill")
            try:
                sx = float(sz[1]) if sz and len(sz) >= 3 else None
                sy = float(sz[2]) if sz and len(sz) >= 3 else None
                d_val = float(dr[2] if dr and len(dr) >= 3 and dr[1] == "oval" else dr[1]) if dr and len(dr) >= 2 else None
            except ValueError:
                sx = sy = d_val = None
            if sx is not None and sy is not None and d_val is not None and min(sx, sy) <= d_val + 0.01:
                if not pad_num:
                    item[2] = "np_thru_hole"
                    layers = kicad_sexp.child(item, "layers")
                    if layers is not None:
                        layers[:] = ["layers", "*.Cu", "*.Mask"]
                    item[:] = [c for c in item if not (isinstance(c, list) and c and c[0] == "remove_unused_layers")]
                    pegs_converted += 1
                else:
                    warnings.append(f"Numbered PTH pad {pad_num!r} has ~0 mm annular ring (size={sx}x{sy}, drill={d_val}); verify against datasheet.")
    if edge_moved:
        sanitizations.append(f"moved {edge_moved} footprint Edge.Cuts graphic(s) to F.Fab")
        warnings.append("EasyEDA footprint contained Edge.Cuts graphics (moved to F.Fab); add any real board cutout explicitly in Placement.")
    if pegs_converted:
        sanitizations.append(f"converted {pegs_converted} unnamed 0mm-annular thru_hole locating peg(s) to np_thru_hole")
    return sanitizations, warnings


def _prepare_footprint(source: pathlib.Path, models_dir: pathlib.Path) -> tuple[str, pathlib.Path | None, str, float | None, list[str], list[str]]:
    text = source.read_text(encoding="utf-8")
    tree = _form(text, "module", "footprint")
    sanitizations, warnings = _sanitize_footprint_tree(tree)
    if sanitizations:
        text = fp_fmt._format_sexp(tree) + "\n"
    blocks = list(_blocks(text, "model"))
    if len(blocks) > 1:
        raise ValueError("expected at most one model reference in the EasyEDA footprint")
    reference = blocks[0][2][1] if blocks and len(blocks[0][2]) > 1 else ""
    raw_model = _choose_model(models_dir, reference)
    model, model_status, model_height, model_warnings = _validate_model(raw_model)
    warnings.extend(model_warnings)
    if blocks:
        start, end, _ = blocks[0]
        replacement = _replace_value(text[start:end], MODEL_PATH, _model_reference(model.name)) if model else ""
        text = text[:start] + replacement + text[end:]
    elif model:
        block = f'(model {_quote(_model_reference(model.name))} (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))'
        text = _insert_block(text, block)
    return text, model, model_status, model_height, sanitizations, warnings


def _model_reference(filename: str) -> str:
    return f"${{KIPRJMOD}}/models/{filename}"


def _check_conflict(path: pathlib.Path, content: bytes, staged_files: dict[pathlib.Path, bytes], overwrite: bool) -> None:
    existing = staged_files.get(path)
    if existing is None and path.is_file():
        existing = path.read_bytes()
    if not overwrite and existing is not None and existing != content:
        raise ValueError(f"{path} already exists with different content. Use --overwrite to replace it")


def _publish_transaction(files: dict[pathlib.Path, bytes]) -> None:
    """Write all target files atomically, rolling back every modified/created file on any error."""
    backups: list[tuple[pathlib.Path, bytes | None]] = []
    try:
        for path, content in files.items():
            prev = path.read_bytes() if path.is_file() else None
            if prev == content:
                continue
            backups.append((path, prev))
            kicad_upgrade.atomic_write_bytes(path, content)
    except BaseException:
        for path, prev in reversed(backups):
            try:
                if prev is None:
                    path.unlink(missing_ok=True)
                else:
                    kicad_upgrade.atomic_write_bytes(path, prev)
            except OSError:
                pass
        raise


def _stage_one_part(
    output: pathlib.Path,
    code: str,
    desc: board_description.Description,
    staged: dict[pathlib.Path, bytes],
    overwrite: bool,
    converter_ver: str,
) -> dict:
    sym_file = output.with_suffix(".kicad_sym")
    fp_dir = output.with_suffix(".pretty")
    sym_up = kicad_upgrade.upgrade_symbol_library(sym_file)
    fp_up = kicad_upgrade.upgrade_footprint_library(fp_dir)
    kicad_upgraded = bool(sym_up and fp_up)

    symbol_text = sym_file.read_text(encoding="utf-8")
    _form(symbol_text, "kicad_symbol_lib")
    symbols = list(_blocks(symbol_text, "symbol"))
    footprints = list(fp_dir.glob("*.kicad_mod"))
    if len(symbols) != 1 or len(footprints) != 1:
        raise ValueError("expected one symbol and one footprint in EasyEDA output")
    start, end, symbol = symbols[0]
    if len(symbol) < 2 or not isinstance(symbol[1], str) or not symbol[1]:
        raise ValueError("EasyEDA generated a symbol without a name")

    project_dir = desc.path("kicad_project").parent
    sym_lib = desc.path("kicad_project").with_suffix(".kicad_sym")
    fp_lib = desc.path("footprint_library")
    source = footprints[0]
    fp_id = f"{fp_lib.stem}:{source.stem}"
    imported_symbol = _symbol_with_footprint(symbol_text[start:end], fp_id)
    base_sym = staged[sym_lib].decode("utf-8") if sym_lib in staged else (sym_lib.read_text(encoding="utf-8") if sym_lib.is_file() else SYMBOL_HEADER)
    merged_sym = _merge_symbol_text(base_sym, imported_symbol, symbol[1], overwrite, str(sym_lib))

    fp_text, model, model_status, model_height, sanitizations, warnings = _prepare_footprint(source, output.with_suffix(".3dshapes"))
    if sanitizations and kicad_upgrade.cli_available():
        source.write_text(fp_text, encoding="utf-8")
        kicad_upgrade.upgrade_footprint_library(fp_dir)
        fp_text = source.read_text(encoding="utf-8")

    asset_sha256s: dict[str, str] = {
        "symbol": hashlib.sha256(imported_symbol.encode("utf-8")).hexdigest().upper(),
        "footprint": hashlib.sha256(fp_text.encode("utf-8")).hexdigest().upper(),
    }
    if model:
        model_bytes = model.read_bytes()
        target_model = project_dir / "models" / model.name
        _check_conflict(target_model, model_bytes, staged, overwrite)
        staged[target_model] = model_bytes
        asset_sha256s["model"] = hashlib.sha256(model_bytes).hexdigest().upper()

    fp_bytes = fp_text.encode("utf-8")
    target_fp = fp_lib / source.name
    _check_conflict(target_fp, fp_bytes, staged, overwrite)
    staged[target_fp] = fp_bytes

    fp_table = desc.path("footprint_table")
    base_fp_tbl = staged[fp_table].decode("utf-8") if fp_table in staged else (fp_table.read_text(encoding="utf-8") if fp_table.is_file() else "(fp_lib_table\n  (version 7)\n)\n")
    staged[fp_table] = _library_table_text(base_fp_tbl, "fp_lib_table", fp_lib, project_dir).encode("utf-8")

    staged[sym_lib] = merged_sym.encode("utf-8")
    sym_table = project_dir / "sym-lib-table"
    base_sym_tbl = staged[sym_table].decode("utf-8") if sym_table in staged else (sym_table.read_text(encoding="utf-8") if sym_table.is_file() else "(sym_lib_table\n  (version 7)\n)\n")
    staged[sym_table] = _library_table_text(base_sym_tbl, "sym_lib_table", sym_lib, project_dir).encode("utf-8")

    return {
        "lcsc": code,
        "converter": "easyeda2kicad",
        "converter_version": converter_ver,
        "kicad_upgraded": kicad_upgraded,
        "symbol_lib_id": f"{sym_lib.stem}:{symbol[1]}",
        "footprint_id": fp_id,
        "model": _model_reference(model.name) if model else None,
        "model_status": model_status,
        "model_height_mm": model_height,
        "pins": _pins(symbol),
        "sanitizations": sanitizations,
        "warnings": warnings,
        "asset_sha256s": asset_sha256s,
        "qualification_state": "candidate",
    }


def fetch_eda_parts(codes: Iterable[str], desc: board_description.Description, *, overwrite: bool = False) -> list[dict]:
    """Fetch, upgrade, sanitize, and transactionally publish EasyEDA parts into the KiCad project."""
    normalized = [code.strip().upper() for code in codes]
    for code in normalized:
        if not re.fullmatch(r"C[0-9]+", code):
            raise ValueError(f"invalid LCSC code {code!r}. Expected a code such as C51904508")
    exe = _find_converter()
    converter_ver = _converter_version()
    staged: dict[pathlib.Path, bytes] = {}
    parts: list[dict] = []
    for code in normalized:
        try:
            with tempfile.TemporaryDirectory(prefix="board-graph-eda-") as tmp:
                output = pathlib.Path(tmp) / "eda"
                result = subprocess.run(
                    [exe, "--full", f"--lcsc_id={code}", "--output", str(output), "--overwrite"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
                )
                if result.returncode:
                    detail = (result.stderr or result.stdout or "").strip()
                    raise ValueError(f"easyeda2kicad exited {result.returncode}\n{detail}".rstrip())
                parts.append(_stage_one_part(output, code, desc, staged, overwrite, converter_ver))
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            raise ValueError(f"{code}: {error}") from error

    manifest_path = desc.path("datasheets") / "eda_imports.json"
    existing_manifest = {"schema": "board-graph/eda-imports/v1", "parts": {}}
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("parts"), dict):
                existing_manifest = loaded
        except (OSError, ValueError):
            pass
    for part in parts:
        existing_manifest["parts"][part["lcsc"]] = part
    staged[manifest_path] = (json.dumps(existing_manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _publish_transaction(staged)
    return parts


def format_part(part: dict) -> str:
    return (f"{part['lcsc']}: symbol={part['symbol_lib_id']} footprint={part['footprint_id']} "
            f"model={part['model'] or part.get('model_status') or 'unavailable'}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="board-graph part-eda", description=__doc__)
    parser.add_argument("--lcsc", action="append", required=True, help="LCSC part code (repeatable)")
    parser.add_argument("--overwrite", action="store_true", help="Replace existing project assets with different content")
    parser.add_argument("--json", action="store_true", help="Print JSON summary")
    board_description.add_argument(parser)
    args = parser.parse_args(argv)
    try:
        desc = board_description.load(args.board_description, root=tool_paths.project_root())
        parts = fetch_eda_parts(args.lcsc, desc, overwrite=args.overwrite)
    except ValueError as error:
        print(f"part-eda: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(parts, indent=2, ensure_ascii=False))
    else:
        for part in parts:
            print(format_part(part))
    return 0


if __name__ == "__main__":
    tool_paths.take_argument()
    raise SystemExit(main())
