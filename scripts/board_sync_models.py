#!/usr/bin/env python3
"""Attach matching STEP 3D models to board footprints offline and sync .pretty/."""
from __future__ import annotations

import argparse
import os
import pathlib
import re
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import board_description  # noqa: E402
import kicad_sexp  # noqa: E402
import kicad_upgrade  # noqa: E402
import tool_paths  # noqa: E402

if __name__ == "__main__":
    tool_paths.take_argument()

TOOL_ROOT = tool_paths.TOOL_ROOT
ROOT = tool_paths.project_root()


def _kicad_python() -> pathlib.Path | None:
    tools_dir = TOOL_ROOT / "tools" / "kicad"
    if str(tools_dir) not in sys.path:
        sys.path.insert(0, str(tools_dir))
    import kicad_install  # noqa: E402

    found = getattr(kicad_install, "KICAD_PYTHON", None)
    return found if isinstance(found, pathlib.Path) and found.is_file() else None


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def match_model_file(models_dir: pathlib.Path, mpn: str = "", fp_name: str = "") -> pathlib.Path | None:
    """Find a STEP/STP file under `models_dir` matching `mpn` or footprint item name."""
    if not models_dir.is_dir():
        return None
    candidates = [p for p in sorted(models_dir.iterdir()) if p.is_file() and p.suffix.lower() in (".step", ".stp")]
    if not candidates:
        return None
    keys = [_norm_key(val) for val in (mpn, fp_name) if val]
    for key in keys:
        for path in candidates:
            if _norm_key(path.stem) == key:
                return path
    return None


def plan_model_bindings(board_path: pathlib.Path, models_dir: pathlib.Path) -> list[dict]:
    """Return [{ref, fp_name, model_rel}] for board footprints matching a STEP file in `models_dir`."""
    tree = kicad_sexp.parse(board_path.read_text(encoding="utf-8"))
    bindings: list[dict] = []
    for fp in kicad_sexp.children(tree, "footprint"):
        ref = str(kicad_sexp.prop(fp, "Reference") or "").strip()
        if not ref:
            continue
        raw_id = str(fp[1]) if len(fp) > 1 else ""
        fp_name = raw_id.split(":", 1)[-1]
        mpn = str(kicad_sexp.prop(fp, ("Manufacturer Part", "MPN")) or kicad_sexp.prop(fp, "Value") or "").strip()
        matched = match_model_file(models_dir, mpn=mpn, fp_name=fp_name)
        if matched is None:
            continue
        bindings.append({
            "ref": ref,
            "fp_name": fp_name,
            "model_path": f"${{KIPRJMOD}}/{models_dir.name}/{matched.name}",
            "existing_models": [str(m[1]) for m in kicad_sexp.children(fp, "model") if len(m) > 1],
        })
    return bindings


def _find_top_level_spans(text: str, tag: str) -> list[tuple[int, int]]:
    """Find (start, end) character spans of depth-1 `(<tag> ...)` blocks in a .kicad_pcb."""
    spans: list[tuple[int, int]] = []
    n = len(text)
    i = 0
    depth = 0
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            i += 1
            continue
        if ch == "(":
            depth += 1
            if depth == 2 and text.startswith(f"({tag}", i) and (i + 1 + len(tag) >= n or text[i + 1 + len(tag)] in " \t\r\n("):
                start = i
                i += 1
                while i < n and depth >= 2:
                    c2 = text[i]
                    if in_str:
                        if c2 == "\\" and i + 1 < n:
                            i += 2
                            continue
                        if c2 == '"':
                            in_str = False
                    elif c2 == '"':
                        in_str = True
                    elif c2 == "(":
                        depth += 1
                    elif c2 == ")":
                        depth -= 1
                    i += 1
                spans.append((start, i))
                continue
        elif ch == ")":
            depth -= 1
        i += 1
    return spans


def _replace_models_in_fp_text(fp_text: str, want_model: str) -> tuple[str, bool]:
    """Replace all `(model ...)` children inside a single footprint block with `want_model`."""
    parsed = kicad_sexp.parse(fp_text)
    have = [str(m[1]) for m in kicad_sexp.children(parsed, "model") if len(m) > 1]
    if have == [want_model]:
        return fp_text, False
    # Strip existing (model ...) blocks at depth 2 inside the footprint
    model_spans = _find_top_level_spans(fp_text, "model")
    out = fp_text
    for s, e in reversed(model_spans):
        out = out[:s].rstrip(" \t") + out[e:].lstrip("\r\n")
    escaped = want_model.replace("\\", "\\\\").replace('"', '\\"')
    model_block = f'\n\t\t(model "{escaped}"\n\t\t\t(offset (xyz 0 0 0))\n\t\t\t(scale (xyz 1 1 1))\n\t\t\t(rotate (xyz 0 0 0))\n\t\t)\n\t'
    close_idx = out.rfind(")")
    out = out[:close_idx].rstrip() + model_block + out[close_idx:]
    return out, True


def apply_models_pure_python(board_path: pathlib.Path, bindings: list[dict]) -> bool:
    """Update `(model ...)` blocks in `.kicad_pcb` directly without SWIG pcbnew."""
    want_by_ref = {b["ref"]: b["model_path"] for b in bindings}
    text = board_path.read_text(encoding="utf-8")
    spans = _find_top_level_spans(text, "footprint")
    changed = False
    for s, e in reversed(spans):
        block = text[s:e]
        parsed = kicad_sexp.parse(block)
        ref = str(kicad_sexp.prop(parsed, "Reference") or "").strip()
        if ref in want_by_ref:
            new_block, did = _replace_models_in_fp_text(block, want_by_ref[ref])
            if did:
                text = text[:s] + new_block + text[e:]
                changed = True
    if changed:
        with tempfile.TemporaryDirectory(prefix=".sync-models-", dir=board_path.parent) as tmp:
            staged = pathlib.Path(tmp) / board_path.name
            staged.write_text(text, encoding="utf-8")
            kicad_upgrade.upgrade_pcb(staged)
            os.replace(staged, board_path)
    print(f"synced {len(bindings)} footprint(s), updated={changed}")
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", type=pathlib.Path, help="Target .kicad_pcb file")
    parser.add_argument("--models-dir", type=pathlib.Path, help="Models folder (default from board.json)")
    parser.add_argument("--no-lib-sync", action="store_true", help="Skip syncing back to .pretty/")
    board_description.add_argument(parser)
    args = parser.parse_args(argv)

    desc = board_description.load(args.board_description, root=ROOT) if args.board_description else board_description.load(root=ROOT)
    board_path = (args.board or desc.path("pcb")).resolve()
    model_dirs = desc.paths("model_folders")
    models_dir = (args.models_dir or (model_dirs[0] if model_dirs else board_path.parent / "models")).resolve()

    bindings = plan_model_bindings(board_path, models_dir)
    if not bindings:
        print(f"no matching STEP models found under {models_dir}")
        return 1
    apply_models_pure_python(board_path, bindings)
    if not args.no_lib_sync:
        sync_script = TOOL_ROOT / "scripts" / "kicad_footprints_to_library.py"
        done = subprocess.run([sys.executable, "-B", str(sync_script), "--board", str(board_path), "--apply"])
        return done.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
