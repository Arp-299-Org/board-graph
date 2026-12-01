#!/usr/bin/env python3
"""Render review views of a KiCad board: per-layer PDFs turned into PNGs, and 3D renders.

Normal Python with pymupdf on the path. KiCad CLI runs through invoke_kicad_cli.py.

    python tools/kicad/render_board_views.py --board X.kicad_pcb --out renders/dir

Produces one PNG per VIEWS entry (the inner-layer views on a four-layer board
only), front_no_pour.png and back_no_pour.png (zones stripped by KiCad's
Python, when it is available), 3d_top.png and 3d_bottom.png.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import tempfile
import uuid
import subprocess
import sys


from kicad_install import KICAD_PYTHON as KICAD_PY

TOOL_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TOOL_ROOT / "scripts"))
import tool_paths  # noqa: E402

if __name__ == "__main__":
    tool_paths.take_argument()

ROOT = tool_paths.project_root()
from board_review_inputs import model_inputs  # noqa: E402

LAUNCHER = TOOL_ROOT / "tools" / "kicad" / "invoke_kicad_cli.py"
HIDDEN: dict = {}

VIEWS = {
    "front_copper": "F.Cu,F.Mask,Edge.Cuts,F.Fab,F.SilkS",
    "back_copper": "B.Cu,B.Mask,Edge.Cuts,B.SilkS",
    "front_copper_only": "F.Cu,Edge.Cuts",
    "back_copper_only": "B.Cu,Edge.Cuts",
    "front_silk_and_mask": "F.SilkS,F.Mask,F.Paste,Edge.Cuts,F.CrtYd",
    "back_silk_and_mask": "B.SilkS,B.Mask,Edge.Cuts",
    "in1_copper": "In1.Cu,Edge.Cuts",   # four-layer boards only; a two-layer board exports these as empty outlines
    "in2_copper": "In2.Cu,Edge.Cuts",
    "all_copper_stack": "F.Cu,In1.Cu,In2.Cu,B.Cu,Edge.Cuts",
}


def cli(*args: str) -> None:
    r = subprocess.run([sys.executable, str(LAUNCHER), *args], capture_output=True, text=True, **HIDDEN)
    if r.returncode != 0:
        raise SystemExit(f"kicad-cli failed: {' '.join(args)}\n{r.stdout}\n{r.stderr}")


def has_pymupdf() -> bool:
    return importlib.util.find_spec("fitz") is not None


def pdf_to_png(pdf: pathlib.Path, png: pathlib.Path, dpi: int = 900) -> None:
    import fitz  # pymupdf
    with fitz.open(str(pdf)) as doc:
        page = doc[0]
        drawings = page.get_drawings()
        clip = page.rect
        if drawings:
            x0 = min(d["rect"].x0 for d in drawings)
            y0 = min(d["rect"].y0 for d in drawings)
            x1 = max(d["rect"].x1 for d in drawings)
            y1 = max(d["rect"].y1 for d in drawings)
            visible = fitz.Rect(x0 - 4, y0 - 4, x1 + 4, y1 + 4) & page.rect
            if not visible.is_empty:
                clip = visible
        page.get_pixmap(dpi=dpi, clip=clip).save(str(png))


def svg_to_png(svg: pathlib.Path, png: pathlib.Path, max_px: int = 1800) -> None:
    """Rasterize a KiCad-exported SVG via wx.svg on hosts without PyMuPDF."""
    code = (
        "import sys, wx, wx.svg\n"
        "svg_path, png_path, max_px = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "app = wx.App(False)\n"
        "img = wx.svg.SVGimage.CreateFromFile(svg_path)\n"
        "scale = max_px / max(img.width, img.height, 1.0)\n"
        "w = max(1, int(round(img.width * scale)))\n"
        "h = max(1, int(round(img.height * scale)))\n"
        "bmp = wx.Bitmap(w, h)\n"
        "dc = wx.MemoryDC(bmp)\n"
        "dc.SetBackground(wx.Brush(wx.WHITE))\n"
        "dc.Clear()\n"
        "gc = wx.GraphicsContext.Create(dc)\n"
        "img.RenderToGC(gc, scale)\n"
        "dc.SelectObject(wx.NullBitmap)\n"
        "if not bmp.SaveFile(png_path, wx.BITMAP_TYPE_PNG):\n"
        "    raise SystemExit('failed to save PNG: ' + png_path)\n"
    )
    r = subprocess.run([str(KICAD_PY), "-c", code, str(svg), str(png), str(max_px)], capture_output=True, text=True, **HIDDEN)
    if r.returncode != 0 or not png.is_file():
        raise SystemExit(f"wx.svg rasterize failed for {svg}:\n{r.stdout}\n{r.stderr}")


def export_layer_view(board: pathlib.Path, layers: str, png: pathlib.Path) -> None:
    if has_pymupdf():
        pdf = png.with_suffix(".pdf")
        cli("pcb", "export", "pdf", "--layers", layers, "--mode-single", "--scale", "0", "--output", str(pdf), str(board))
        pdf_to_png(pdf, png)
        pdf.unlink()
    else:
        svg = png.with_suffix(".svg")
        cli("pcb", "export", "svg", "--layers", layers, "--mode-single", "--page-size-mode", "2",
            "--exclude-drawing-sheet", "--output", str(svg), str(board))
        svg_to_png(svg, png)
        svg.unlink()


def strip_zones(board: pathlib.Path, out: pathlib.Path) -> bool:
    """Write a copy of `board` to `out` with copper pour `(zone ...)` blocks removed, preserving rule areas."""
    text = board.read_text(encoding="utf-8")
    out_parts: list[str] = []
    n = len(text)
    i = 0
    depth = 0
    in_str = False
    stripped = False
    while i < n:
        ch = text[i]
        if in_str:
            out_parts.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                out_parts.append(text[i])
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out_parts.append(ch)
            i += 1
            continue
        if ch == "(" and depth == 1 and text[i : i + 6] in ("(zone ", "(zone\n", "(zone\r", "(zone\t"):
            start = i
            zdepth = 0
            zin_str = False
            j = i
            while j < n:
                c = text[j]
                if zin_str:
                    if c == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if c == '"':
                        zin_str = False
                else:
                    if c == '"':
                        zin_str = True
                    elif c == "(":
                        zdepth += 1
                    elif c == ")":
                        zdepth -= 1
                        if zdepth == 0:
                            j += 1
                            break
                j += 1
            block = text[start:j]
            if "(keepout" in block:
                out_parts.append(block)
            else:
                stripped = True
            i = j
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        out_parts.append(ch)
        i += 1
    if not stripped:
        return False
    out.write_text("".join(out_parts), encoding="utf-8")
    return True


def resolve_board_arg(raw: str, root: pathlib.Path = ROOT) -> pathlib.Path:
    """Resolve a `.kicad_pcb` path, a board folder containing `board.json`, or a board name."""
    candidate = pathlib.Path(raw)
    if candidate.is_file():
        return candidate.resolve()
    if not candidate.is_absolute() and (root / candidate).is_file():
        return (root / candidate).resolve()
    import board_description
    import boards
    for folder in (candidate, *( () if candidate.is_absolute() else (root / candidate,) )):
        desc = folder / "board.json"
        if folder.is_dir() and desc.is_file():
            return board_description.load(desc, root=root).path("pcb").resolve()
    try:
        found = boards.find(raw, root=root)
    except boards.BoardsError:
        return candidate.resolve()
    return board_description.load(found.description, root=root).path("pcb").resolve()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", type=str, required=True)
    ap.add_argument("--out", type=pathlib.Path, required=True)
    ap.add_argument("--quality", choices=("basic", "high"), default="basic",
                    help="KiCad 3D render quality (default: basic).")
    args = ap.parse_args()
    board = resolve_board_arg(args.board)
    if not board.is_file():
        raise SystemExit(f"board file not found: {board}")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    render_snapshot(board, out, quality=args.quality)


def render_snapshot(board, out, root=None, *, quality="basic"):
    # Keep the source beside its models, with a private filename throughout this render.
    with tempfile.TemporaryDirectory(prefix="board-views-") as folder:
        stage = pathlib.Path(folder)
        saved = board.with_name(f".review-{uuid.uuid4().hex}.kicad_pcb")
        project = saved.with_suffix(".kicad_pro")
        try:
            content = board.read_bytes()
            model_dir = stage / "models"
            model_dir.mkdir()
            project_root = root or (ROOT if board.is_relative_to(ROOT) else board.parent)
            models, frozen = model_inputs(content.decode("utf-8"), board.parent, project_root, freeze=model_dir)
            saved.write_bytes(frozen.encode("utf-8"))
            if board.with_suffix(".kicad_pro").is_file():
                shutil.copyfile(board.with_suffix(".kicad_pro"), project)
            render_views(saved, stage, quality=quality)
            images = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(stage.glob("*.png"))}
            if not images:
                raise ValueError("The board render produced no images")
            receipt = {"schema": "board-graph/board-render/v2", "models": models,
                       "board_sha256": hashlib.sha256(content).hexdigest(), "images": images}
            missing = [ref for ref, value in models.items() if value is None]
            if missing:
                print("Render cannot establish placement approval. Unverified models: " + ", ".join(missing), file=sys.stderr)
            for name in images:
                shutil.copyfile(stage / name, out / name)
            for view in (*VIEWS, "front_no_pour", "back_no_pour", "3d_top", "3d_bottom"):
                name = f"{view}.png"
                if name not in images:
                    (out / name).unlink(missing_ok=True)
            (out / "board-render.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        finally:
            for path in (saved, project, saved.with_suffix(".kicad_prl")):
                path.unlink(missing_ok=True)


def render_views(board, out, *, quality="basic"):
    four_layer = '"In1.Cu"' in board.read_text(encoding="utf-8")
    jobs: list[tuple[pathlib.Path, object]] = []
    for name, layers in VIEWS.items():
        if not four_layer:
            if name.startswith("in"):
                continue
            if name == "all_copper_stack":
                layers = "F.Cu,B.Cu,Edge.Cuts"
        png = out / f"{name}.png"
        jobs.append((png, lambda b=board, ly=layers, p=png: export_layer_view(b, ly, p)))
    nz = out / "_no_zones.kicad_pcb"
    has_nz = strip_zones(board, nz)
    if has_nz:
        for name, layers in (("front_no_pour", "F.Cu,Edge.Cuts,F.Fab"), ("back_no_pour", "B.Cu,Edge.Cuts")):
            png = out / f"{name}.png"
            jobs.append((png, lambda b=nz, ly=layers, p=png: export_layer_view(b, ly, p)))
    for side in ("top", "bottom"):
        png = out / f"3d_{side}.png"
        jobs.append((
            png,
            lambda s=side, p=png: cli(
                "pcb", "render", "--side", s, "--zoom", "0.9", "--width", "1600", "--height", "1600",
                "--quality", quality, "--output", str(p), str(board),
            ),
        ))
    workers = max(1, min(4, os.cpu_count() or 2))
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [(png, pool.submit(fn)) for png, fn in jobs]
            for png, fut in futures:
                fut.result()
                print("wrote", png)
    finally:
        if has_nz:
            for stray in (nz, nz.with_suffix(".kicad_pro"), nz.with_suffix(".kicad_prl")):
                stray.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
