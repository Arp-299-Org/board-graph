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
MODEL_OFFSET = re.compile(r"\(offset\s+\(xyz\s+[^)]+\)\s*\)")
_WRL_POINT_BLOCK = re.compile(r"\bpoint\s*\[([^\]]+)\]", re.S)
_FLOAT_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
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


def _fmt_mm(value: float) -> str:
    clean = 0.0 if abs(value) < 1e-4 else round(float(value), 4)
    return f"{clean:.4f}".rstrip("0").rstrip(".") or "0"


def _wrl_bounds(path: pathlib.Path, *, scale, rotate, offset) -> dict | None:
    """Return transformed XYZ bounds in mm for a VRML 2.0 file (1 WRL unit = 2.54 mm)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    pts: list[tuple[float, float, float]] = []
    for match in _WRL_POINT_BLOCK.finditer(text):
        nums = [float(v) for v in _FLOAT_RE.findall(match.group(1))]
        for idx in range(0, len(nums) - 2, 3):
            raw = (nums[idx] * 2.54, nums[idx + 1] * 2.54, nums[idx + 2] * 2.54)
            pts.append(board_space.transform_point(raw, scale, rotate, offset))
    if not pts:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    zs = [p[2] for p in pts]
    return {
        "x_min_mm": min(xs), "x_max_mm": max(xs),
        "y_min_mm": min(ys), "y_max_mm": max(ys),
        "z_min_mm": min(zs), "z_max_mm": max(zs),
    }


def _find_sibling_wrl(folder: pathlib.Path, step_path: pathlib.Path, reference: str) -> pathlib.Path | None:
    wrls = sorted(p for p in folder.glob("*") if p.is_file() and p.suffix.lower() == ".wrl")
    if not wrls:
        return None
    for stem in (step_path.stem, pathlib.PureWindowsPath(reference).stem):
        if stem:
            matched = [p for p in wrls if p.stem == stem]
            if len(matched) == 1:
                return matched[0]
    return wrls[0] if len(wrls) == 1 else None


def _model_transform(model_sexp: list | None) -> tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]:
    if model_sexp is None:
        return (1.0, 1.0, 1.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
    try:
        scale = tuple(float(v) for v in board_space._model_vector(model_sexp, "scale", (1, 1, 1)))
        rotate = tuple(float(v) for v in board_space._model_vector(model_sexp, "rotate", (0, 0, 0)))
        offset = tuple(float(v) for v in board_space._model_vector(model_sexp, "offset", (0, 0, 0)))
        return scale, rotate, offset
    except (ValueError, TypeError):
        return (1.0, 1.0, 1.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)


def _replace_offset(block: str, offset: tuple[float, float, float]) -> str:
    xyz = f"(offset (xyz {_fmt_mm(offset[0])} {_fmt_mm(offset[1])} {_fmt_mm(offset[2])}))"
    if MODEL_OFFSET.search(block):
        return MODEL_OFFSET.sub(xyz, block, count=1)
    match = MODEL_PATH.match(block)
    if match is None:
        return block
    return block[:match.end(1)] + " " + xyz + block[match.end(1):]


def _validate_and_align_model(
    model: pathlib.Path | None,
    *,
    models_dir: pathlib.Path | None = None,
    reference: str = "",
    scale: tuple[float, float, float] = (1.0, 1.0, 1.0),
    rotate: tuple[float, float, float] = (0.0, 0.0, 0.0),
    existing_offset: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> tuple[pathlib.Path | None, str, float | None, tuple[float, float, float], bool, list[str]]:
    if model is None:
        return None, "missing", None, existing_offset, False, [
            "No 3D STEP model in EasyEDA output; build or attach one in Models with make-step."
        ]
    if model.suffix.lower() == ".wrl":
        return None, "rejected_wrl_only", None, existing_offset, False, [
            f"EasyEDA only provided VRML ({model.name}); rejected so Models builds a verified STEP with make-step."
        ]
    try:
        raw_bounds = board_space.model_bounds(model, scale=scale, rotate=rotate, offset=(0.0, 0.0, 0.0))
    except (OSError, ValueError):
        raw_bounds = None
    if raw_bounds is None:
        return None, "rejected_flat_or_unmeasurable", None, existing_offset, False, [
            f"EasyEDA STEP {model.name} could not be measured; rejected so Models builds a verified STEP with make-step."
        ]
    z_span = raw_bounds["body_top_mm"] - raw_bounds["bottom_mm"]
    if z_span <= _MIN_MODEL_HEIGHT_MM:
        return None, "rejected_flat_or_unmeasurable", round(float(raw_bounds["body_top_mm"]), 2), existing_offset, False, [
            f"EasyEDA STEP {model.name} has Z thickness {z_span:.2f} mm (<= {_MIN_MODEL_HEIGHT_MM} mm); rejected so Models builds a verified STEP with make-step."
        ]

    warnings: list[str] = []
    aligned_offset = existing_offset
    offset_changed = False
    if models_dir is not None and not raw_bounds["has_assembly_transform"]:
        wrl = _find_sibling_wrl(models_dir, model, reference)
        wrl_bounds = _wrl_bounds(wrl, scale=scale, rotate=rotate, offset=existing_offset) if wrl else None
        if wrl_bounds is not None:
            w_span = (
                wrl_bounds["x_max_mm"] - wrl_bounds["x_min_mm"],
                wrl_bounds["y_max_mm"] - wrl_bounds["y_min_mm"],
                wrl_bounds["z_max_mm"] - wrl_bounds["z_min_mm"],
            )
            s_span = (
                raw_bounds["x_max_mm"] - raw_bounds["x_min_mm"],
                raw_bounds["y_max_mm"] - raw_bounds["y_min_mm"],
                raw_bounds["z_max_mm"] - raw_bounds["z_min_mm"],
            )
            if all(abs(w_span[i] - s_span[i]) <= max(0.5, 0.15 * max(w_span[i], s_span[i])) for i in range(3)):
                dx = ((wrl_bounds["x_min_mm"] + wrl_bounds["x_max_mm"]) - (raw_bounds["x_min_mm"] + raw_bounds["x_max_mm"])) / 2.0
                dy = ((wrl_bounds["y_min_mm"] + wrl_bounds["y_max_mm"]) - (raw_bounds["y_min_mm"] + raw_bounds["y_max_mm"])) / 2.0
                dz = ((wrl_bounds["z_min_mm"] + wrl_bounds["z_max_mm"]) - (raw_bounds["z_min_mm"] + raw_bounds["z_max_mm"])) / 2.0
                aligned_offset = tuple(0.0 if abs(d) < 1e-4 else round(d, 4) for d in (dx, dy, dz))
                offset_changed = any(abs(aligned_offset[i] - existing_offset[i]) > 1e-4 for i in range(3))
            else:
                warnings.append(
                    f"EasyEDA STEP {model.name} and WRL bounding boxes differ "
                    f"({tuple(round(v, 2) for v in s_span)} vs {tuple(round(v, 2) for v in w_span)} mm); "
                    "kept existing footprint offset, verify 3D alignment in Models."
                )

    final_bounds = board_space.model_bounds(model, scale=scale, rotate=rotate, offset=aligned_offset)
    top = round(float(final_bounds["body_top_mm"]), 2) if final_bounds else round(float(raw_bounds["body_top_mm"]), 2)
    if top <= _MIN_MODEL_HEIGHT_MM:
        warnings.append(
            f"EasyEDA STEP {model.name} top sits at {top} mm (<= {_MIN_MODEL_HEIGHT_MM} mm) without WRL alignment; "
            "verify or adjust footprint (offset (xyz ...)) in Models."
        )
    return model, "ok", top, aligned_offset, offset_changed, warnings


def _validate_model(model: pathlib.Path | None) -> tuple[pathlib.Path | None, str, float | None, list[str]]:
    chosen, status, top, _, _, warnings = _validate_and_align_model(model)
    return chosen, status, top, warnings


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


def _prepare_footprint(
    source: pathlib.Path, models_dir: pathlib.Path
) -> tuple[str, pathlib.Path | None, str, float | None, list[float] | None, list[str], list[str]]:
    text = source.read_text(encoding="utf-8")
    tree = _form(text, "module", "footprint")
    sanitizations, warnings = _sanitize_footprint_tree(tree)
    if sanitizations:
        text = fp_fmt._format_sexp(tree) + "\n"
    blocks = list(_blocks(text, "model"))
    if len(blocks) > 1:
        raise ValueError("expected at most one model reference in the EasyEDA footprint")
    model_sexp = blocks[0][2] if blocks else None
    reference = model_sexp[1] if model_sexp and len(model_sexp) > 1 else ""
    scale, rotate, existing_offset = _model_transform(model_sexp)
    raw_model = _choose_model(models_dir, reference)
    model, model_status, model_height, aligned_offset, offset_changed, model_warnings = _validate_and_align_model(
        raw_model,
        models_dir=models_dir,
        reference=reference,
        scale=scale,
        rotate=rotate,
        existing_offset=existing_offset,
    )
    warnings.extend(model_warnings)
    if blocks:
        start, end, _ = blocks[0]
        if model:
            replacement = _replace_value(text[start:end], MODEL_PATH, _model_reference(model.name))
            if offset_changed:
                replacement = _replace_offset(replacement, aligned_offset)
                sanitizations.append(
                    f"aligned STEP 3D model offset to ({_fmt_mm(aligned_offset[0])}, "
                    f"{_fmt_mm(aligned_offset[1])}, {_fmt_mm(aligned_offset[2])}) mm from EasyEDA WRL"
                )
        else:
            replacement = ""
        text = text[:start] + replacement + text[end:]
    elif model:
        ox, oy, oz = (_fmt_mm(v) for v in aligned_offset)
        block = f'(model {_quote(_model_reference(model.name))} (offset (xyz {ox} {oy} {oz})) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))'
        text = _insert_block(text, block)
        if offset_changed:
            sanitizations.append(f"aligned STEP 3D model offset to ({ox}, {oy}, {oz}) mm from EasyEDA WRL")
    model_offset = [round(v, 4) for v in aligned_offset] if model else None
    return text, model, model_status, model_height, model_offset, sanitizations, warnings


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

    fp_text, model, model_status, model_height, model_offset, sanitizations, warnings = _prepare_footprint(source, output.with_suffix(".3dshapes"))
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
        "model_offset_mm": model_offset,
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
