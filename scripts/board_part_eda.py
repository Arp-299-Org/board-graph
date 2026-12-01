#!/usr/bin/env python3
"""Import EasyEDA symbols, footprints, and 3D models by LCSC part code."""
from __future__ import annotations

import argparse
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
import kicad_sexp
import tool_paths
from board_sync_models import _find_top_level_spans


SYMBOL_HEADER = '(kicad_symbol_lib\n  (version 20231120)\n  (generator "board-graph")\n)\n'
ATOM = r'"(?:\\.|[^"\\])*"|[^\s()]+'
FOOTPRINT_VALUE = re.compile(rf'\(property\s+(?:"Footprint"|Footprint)\s+({ATOM})')
MODEL_PATH = re.compile(rf"\(model\s+({ATOM})")


def _find_converter() -> str:
    if exe := shutil.which("easyeda2kicad"):
        return exe
    for python in (sys.executable, os.environ.get("KICAD_IPC_PYTHON")):
        if python and (exe := shutil.which("easyeda2kicad", path=str(pathlib.Path(python).parent))):
            return exe
    raise ValueError("easyeda2kicad is missing. Install it with python -m pip install easyeda2kicad==1.0.1")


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


def _merge_symbol(path: pathlib.Path, symbol_text: str, name: str, overwrite: bool) -> str:
    text = path.read_text(encoding="utf-8") if path.is_file() else SYMBOL_HEADER
    _form(text, "kicad_symbol_lib")
    for start, end, symbol in _blocks(text, "symbol"):
        if symbol[1:2] == [name]:
            if symbol == kicad_sexp.parse(symbol_text):
                return text
            if not overwrite:
                raise ValueError(f"{path}: symbol {name!r} already exists with different content. Use --overwrite to replace it")
            return text[:start] + symbol_text + text[end:]
    return _insert_block(text, symbol_text)


def _library_table(path: pathlib.Path, tag: str, library: pathlib.Path, project_dir: pathlib.Path) -> str:
    text = path.read_text(encoding="utf-8") if path.is_file() else f"({tag}\n  (version 7)\n)\n"
    _form(text, tag)
    uri = "${KIPRJMOD}/" + library.relative_to(project_dir).as_posix()
    entry = f'(lib (name {_quote(library.stem)})(type "KiCad")(uri {_quote(uri)})(options "")(descr ""))'
    for start, end, lib in _blocks(text, "lib"):
        if kicad_sexp.child(lib, "name") == ["name", library.stem]:
            if kicad_sexp.child(lib, "uri") == ["uri", uri] and kicad_sexp.child(lib, "type") == ["type", "KiCad"]:
                return text
            return text[:start] + entry + text[end:]
    return _insert_block(text, entry)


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
    models = sorted(p for p in folder.glob("*") if p.is_file() and p.suffix.lower() in (".step", ".wrl"))
    stem = pathlib.PureWindowsPath(reference).stem
    matching = [p for p in models if p.stem == stem]
    for suffix in (".step", ".wrl"):
        candidates = [p for p in (matching or models) if p.suffix.lower() == suffix]
        if len(candidates) > 1:
            raise ValueError(f"multiple {suffix} files in EasyEDA output")
        if candidates:
            return candidates[0]
    return None


def _prepare_footprint(source: pathlib.Path, models_dir: pathlib.Path) -> tuple[str, pathlib.Path | None]:
    text = source.read_text(encoding="utf-8")
    _form(text, "module", "footprint")
    blocks = list(_blocks(text, "model"))
    if len(blocks) > 1:
        raise ValueError("expected at most one model reference in the EasyEDA footprint")
    reference = blocks[0][2][1] if blocks and len(blocks[0][2]) > 1 else ""
    model = _choose_model(models_dir, reference)
    if blocks:
        start, end, _ = blocks[0]
        replacement = _replace_value(text[start:end], MODEL_PATH, _model_reference(model.name)) if model else ""
        text = text[:start] + replacement + text[end:]
    elif model:
        block = f'(model {_quote(_model_reference(model.name))} (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))'
        text = _insert_block(text, block)
    return text, model


def _model_reference(filename: str) -> str:
    return f"${{KIPRJMOD}}/models/{filename}"


def _asset(path: pathlib.Path, content: bytes, overwrite: bool) -> bytes:
    if not overwrite and path.is_file() and path.read_bytes() != content:
        raise ValueError(f"{path} already exists with different content. Use --overwrite to replace it")
    return content


def _write_changed(path: pathlib.Path, content: bytes) -> None:
    if path.is_file() and path.read_bytes() == content:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        staged = pathlib.Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            staged.replace(path)
        finally:
            handle.close()
            staged.unlink(missing_ok=True)


def _import_part(output: pathlib.Path, code: str, desc: board_description.Description, overwrite: bool) -> dict:
    symbol_text = output.with_suffix(".kicad_sym").read_text(encoding="utf-8")
    _form(symbol_text, "kicad_symbol_lib")
    symbols = list(_blocks(symbol_text, "symbol"))
    footprints = list(output.with_suffix(".pretty").glob("*.kicad_mod"))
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
    merged = _merge_symbol(sym_lib, imported_symbol, symbol[1], overwrite)
    fp_text, model = _prepare_footprint(source, output.with_suffix(".3dshapes"))
    summary = {
        "lcsc": code, "symbol_lib_id": f"{sym_lib.stem}:{symbol[1]}", "footprint_id": fp_id,
        "model": _model_reference(model.name) if model else None, "pins": _pins(symbol),
    }
    files = {}
    if model:
        target = project_dir / "models" / model.name
        files[target] = _asset(target, model.read_bytes(), overwrite)
    target = fp_lib / source.name
    files[target] = _asset(target, fp_text.encode("utf-8"), overwrite)
    fp_table = desc.path("footprint_table")
    files[fp_table] = _library_table(fp_table, "fp_lib_table", fp_lib, project_dir).encode("utf-8")
    files[sym_lib] = merged.encode("utf-8")
    sym_table = project_dir / "sym-lib-table"
    files[sym_table] = _library_table(sym_table, "sym_lib_table", sym_lib, project_dir).encode("utf-8")
    for path, content in files.items():
        _write_changed(path, content)
    return summary


def fetch_eda_parts(codes: Iterable[str], desc: board_description.Description, *, overwrite: bool = False) -> list[dict]:
    """Fetch and merge EasyEDA parts into the selected KiCad project libraries."""
    normalized = [code.strip().upper() for code in codes]
    for code in normalized:
        if not re.fullmatch(r"C[0-9]+", code):
            raise ValueError(f"invalid LCSC code {code!r}. Expected a code such as C51904508")
    exe = _find_converter()
    parts = []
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
                parts.append(_import_part(output, code, desc, overwrite))
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            raise ValueError(f"{code}: {error}") from error
    return parts


def format_part(part: dict) -> str:
    return (f"{part['lcsc']}: symbol={part['symbol_lib_id']} footprint={part['footprint_id']} "
            f"model={part['model'] or 'unavailable'}")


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
