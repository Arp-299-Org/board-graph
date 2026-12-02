#!/usr/bin/env python3
"""Deterministic PCBWay fabrication packager: Gerbers + drill ZIP, BOM, CPL, IPC-D-356, SHA256SUMS."""
from __future__ import annotations

import argparse
import concurrent.futures
import csv
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import zipfile


def _kicad_cli() -> str:
    return os.environ.get("KICAD_CLI") or shutil.which("kicad-cli-nightly") or shutil.which("kicad-cli") or "kicad-cli-nightly"


def _write_bom(project_dir: pathlib.Path, bom_path: pathlib.Path) -> int:
    circuit = json.loads((project_dir / "circuit.json").read_text(encoding="utf-8"))
    parts_data = json.loads((project_dir / "parts.json").read_text(encoding="utf-8"))
    cparts = circuit.get("parts") or {}
    rows = []
    for idx, (mpn, info) in enumerate((parts_data.get("parts") or {}).items(), 1):
        refs = sorted(info.get("refs") or [])
        if not refs:
            continue
        cspec = cparts.get(refs[0]) or {}
        val = str(cspec.get("value") or cspec.get("part") or mpn)
        rows.append([
            idx, " ".join(refs), len(refs),
            info.get("manufacturer", ""), mpn,
            info.get("supplier", ""), info.get("sku", ""),
            info.get("assembly", ""), val,
            info.get("footprint") or "", info.get("description", ""),
        ])
    with bom_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Item #", "Designator", "Qty", "Manufacturer", "Mfg Part #", "Supplier", "Supplier SKU", "Assembly", "Value", "Footprint", "Description"])
        w.writerows(rows)
    return len(rows)


def _normalize_cpl(raw_pos: pathlib.Path, cpl_path: pathlib.Path) -> int:
    rows = []
    with raw_pos.open("r", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            ref = (r.get("Ref") or r.get("Designator") or "").strip()
            if not ref or re.match(r"^H\d+$", ref):
                continue
            side = (r.get("Side") or r.get("Layer") or "top").strip().lower()
            layer = "Bottom" if "bot" in side or side == "b" else "Top"
            rows.append([
                ref,
                f"{float(r.get('PosX') or r.get('Mid X') or 0):.3f}mm",
                f"{float(r.get('PosY') or r.get('Mid Y') or 0):.3f}mm",
                layer,
                f"{float(r.get('Rot') or r.get('Rotation') or 0):.1f}",
            ])
    with cpl_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
        w.writerows(rows)
    return len(rows)


def package_project(project_dir: pathlib.Path, *, skip_drc: bool = False) -> dict:
    t0 = time.monotonic()
    project_dir = project_dir.resolve()
    pcbs = sorted((project_dir / "board").glob("*.kicad_pcb"))
    if not pcbs:
        raise FileNotFoundError(f"no .kicad_pcb found in {project_dir / 'board'}")
    pcb_path = pcbs[0]
    name = pcb_path.stem
    cli = _kicad_cli()

    if not skip_drc:
        drc_path = project_dir / "board" / "_pkg_drc.json"
        r = subprocess.run([cli, "pcb", "drc", "--format", "json", "--severity-all", "--refill-zones", "--output", str(drc_path), str(pcb_path)], capture_output=True, text=True, timeout=60)
        if r.returncode != 0 or not drc_path.is_file():
            raise RuntimeError(f"pre-package DRC failed: {r.stderr[-200:].strip()}")
        drc = json.loads(drc_path.read_text(encoding="utf-8"))
        unconn = len(drc.get("unconnected_items") or [])
        errs = [v for v in (drc.get("violations") or []) if v.get("severity") == "error"]
        drc_path.unlink(missing_ok=True)
        if unconn or errs:
            raise RuntimeError(f"cannot package unverified PCB: unconnected={unconn}, errors={len(errs)}")

    fab_dir = project_dir / "board" / "fab"
    if fab_dir.exists():
        shutil.rmtree(fab_dir)
    gerb_dir = fab_dir / "gerbers"
    gerb_dir.mkdir(parents=True)

    raw_pos = fab_dir / "_raw_pos.csv"
    ipc_path = fab_dir / "netlist.ipc"
    jobs = [
        ("gerbers", [cli, "pcb", "export", "gerbers", "--layers", "F.Cu,B.Cu,F.Paste,B.Paste,F.SilkS,B.SilkS,F.Mask,B.Mask,Edge.Cuts", "--subtract-soldermask", "--use-drill-file-origin", "-o", str(gerb_dir), str(pcb_path)]),
        ("drill", [cli, "pcb", "export", "drill", "--format", "excellon", "--excellon-units", "mm", "--excellon-separate-th", "-o", str(gerb_dir), str(pcb_path)]),
        ("ipcd356", [cli, "pcb", "export", "ipcd356", "-o", str(ipc_path), str(pcb_path)]),
        ("pos", [cli, "pcb", "export", "pos", "--side", "both", "--format", "csv", "--units", "mm", "-o", str(raw_pos), str(pcb_path)]),
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [(lbl, pool.submit(subprocess.run, cmd, capture_output=True, text=True, timeout=60)) for lbl, cmd in jobs]
        for lbl, fut in futs:
            res = fut.result()
            if res.returncode != 0:
                raise RuntimeError(f"kicad-cli export {lbl} failed: {(res.stderr or res.stdout)[-200:].strip()}")

    zip_path = fab_dir / f"{name}_gerbers.zip"
    gerb_files = sorted(p for p in gerb_dir.iterdir() if p.is_file())
    if not gerb_files:
        raise RuntimeError("no Gerber or drill files generated")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for gf in gerb_files:
            zf.write(gf, arcname=gf.name)

    cpl_path = fab_dir / f"{name}_CPL.csv"
    cpl_count = _normalize_cpl(raw_pos, cpl_path)
    raw_pos.unlink(missing_ok=True)
    bom_path = fab_dir / f"{name}_BOM.csv"
    bom_count = _write_bom(project_dir, bom_path)

    deliverables = [zip_path, bom_path, cpl_path, ipc_path]
    for p in deliverables:
        if not p.is_file() or p.stat().st_size == 0:
            raise RuntimeError(f"missing or empty deliverable: {p.name}")
    sums = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}" for p in deliverables]
    (fab_dir / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "fab_dir": str(fab_dir),
        "gerbers_zip": zip_path.name,
        "bom": bom_path.name,
        "bom_rows": bom_count,
        "cpl": cpl_path.name,
        "cpl_rows": cpl_count,
        "ipc": ipc_path.name,
        "det_pkg_sec": round(time.monotonic() - t0, 3),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("project", type=pathlib.Path, help="Project directory")
    ap.add_argument("--skip-drc", action="store_true", help="Skip pre-package DRC check")
    args = ap.parse_args(argv)
    rep = package_project(args.project, skip_drc=args.skip_drc)
    print(f"PACKAGE ok={rep['ok']} zip={rep['gerbers_zip']} bom={rep['bom']}({rep['bom_rows']}) cpl={rep['cpl']}({rep['cpl_rows']}) ipc={rep['ipc']} DET_PKG={rep['det_pkg_sec']:.3f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
