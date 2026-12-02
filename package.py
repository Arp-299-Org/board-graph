#!/usr/bin/env python3
"""Deterministic PCBWay fabrication packager: Gerbers + drill ZIP, BOM, SMT CPL, IPC-D-356, SHA256SUMS."""
from __future__ import annotations

import argparse
import concurrent.futures
import csv
import hashlib
import math
import pathlib
import shutil
import subprocess
import sys
import time
import zipfile

REPO = pathlib.Path(__file__).resolve().parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
import kicad_lib


def _write_bom(project_dir: pathlib.Path, bom_path: pathlib.Path) -> tuple[int, set[str]]:
    circuit, parts_data, _ = kicad_lib.load_project_refs(project_dir)
    cparts = circuit.get("parts") or {}
    rows = []
    smt_refs: set[str] = set()
    item_no = 0
    for mpn, info in (parts_data.get("parts") or {}).items():
        if str(info.get("assembly") or "").lower() in ("module", "pcb_feature"):
            continue
        refs = sorted(info.get("refs") or [])
        if not refs:
            continue
        if str(info.get("assembly") or "").lower() == "smt":
            smt_refs.update(refs)
        item_no += 1
        cspec = cparts.get(refs[0]) or {}
        val = str(cspec.get("value") or cspec.get("part") or mpn)
        rows.append([
            item_no, ", ".join(refs), len(refs),
            info.get("manufacturer", ""), mpn,
            info.get("supplier", ""), info.get("sku", ""),
            info.get("assembly", ""), val,
            info.get("footprint") or "", info.get("description", ""),
        ])
    if not rows:
        raise RuntimeError("BOM has 0 component rows")
    with bom_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Item #", "Designator", "Qty", "Manufacturer", "Mfg Part #", "Supplier", "Supplier SKU", "Assembly", "Value", "Footprint", "Description"])
        w.writerows(rows)
    return len(rows), smt_refs


def _normalize_cpl(raw_pos: pathlib.Path, cpl_path: pathlib.Path, smt_refs: set[str]) -> int:
    rows = []
    emitted: set[str] = set()
    with raw_pos.open("r", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            ref = (r.get("Ref") or r.get("Designator") or "").strip()
            if not ref or ref not in smt_refs:
                continue
            raw_x = r.get("PosX") if r.get("PosX") is not None else r.get("Mid X")
            raw_y = r.get("PosY") if r.get("PosY") is not None else r.get("Mid Y")
            raw_rot = r.get("Rot") if r.get("Rot") is not None else r.get("Rotation")
            if raw_x is None or raw_y is None or raw_rot is None:
                raise RuntimeError(f"CPL row for {ref} missing X/Y/Rot fields")
            side = (r.get("Side") or r.get("Layer") or "top").strip().lower()
            layer = "Bottom" if "bot" in side or side == "b" else "Top"
            fx, fy, rot = float(raw_x), float(raw_y), float(raw_rot) % 360.0
            if not (math.isfinite(fx) and math.isfinite(fy) and math.isfinite(rot)):
                raise RuntimeError(f"CPL row for {ref} has non-finite coordinates/rotation")
            rows.append([ref, f"{fx:.3f}mm", f"{fy:.3f}mm", layer, f"{rot:.1f}"])
            emitted.add(ref)
    if missing_smt := sorted(smt_refs - emitted):
        raise RuntimeError(f"CPL missing SMT designators from BOM: {missing_smt}")
    with cpl_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
        w.writerows(rows)
    return len(rows)


def package_project(project_dir: pathlib.Path, *, skip_drc: bool = False) -> dict:
    t0 = time.monotonic()
    project_dir = project_dir.resolve()
    pcb_path = kicad_lib.select_pcb(project_dir)
    name = pcb_path.stem
    cli = kicad_lib.kicad_cli()

    if not skip_drc:
        drc = kicad_lib.drc_matches_pcb(pcb_path.parent / "renders" / "drc_routed.json", pcb_path, allow_unconnected=False)
        if drc is None:
            drc_path = project_dir / "board" / "_pkg_drc.json"
            drc = kicad_lib.run_drc(pcb_path, drc_path, refill_zones=True, allow_unconnected=False)
            drc_path.unlink(missing_ok=True)
        if not drc["ok"]:
            raise RuntimeError(f"cannot package unverified PCB: unconnected={drc['unconnected']}, errors={len(drc['errors'])} ({'; '.join(drc['errors'][:3])})")

    # Stage into temporary directory so prior board/fab/ is preserved on failure
    stage_dir = project_dir / "board" / "_fab_tmp"
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    gerb_dir = stage_dir / "gerbers"
    gerb_dir.mkdir(parents=True)

    raw_pos = stage_dir / "_raw_pos.csv"
    ipc_path = stage_dir / "netlist.ipc"
    jobs = [
        ("gerbers", [cli, "pcb", "export", "gerbers", "--layers", "F.Cu,B.Cu,F.Paste,B.Paste,F.SilkS,B.SilkS,F.Mask,B.Mask,Edge.Cuts", "--subtract-soldermask", "--use-drill-file-origin", "--check-zones", "-o", str(gerb_dir), str(pcb_path)]),
        ("drill", [cli, "pcb", "export", "drill", "--format", "excellon", "--drill-origin", "plot", "--excellon-units", "mm", "--excellon-separate-th", "-o", str(gerb_dir), str(pcb_path)]),
        ("ipcd356", [cli, "pcb", "export", "ipcd356", "-o", str(ipc_path), str(pcb_path)]),
        ("pos", [cli, "pcb", "export", "pos", "--side", "both", "--format", "csv", "--units", "mm", "--use-drill-file-origin", "--smd-only", "--exclude-fp-th", "--exclude-dnp", "-o", str(raw_pos), str(pcb_path)]),
    ]
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [(lbl, pool.submit(subprocess.run, cmd, capture_output=True, text=True, timeout=60)) for lbl, cmd in jobs]
            for lbl, fut in futs:
                res = fut.result()
                if res.returncode != 0:
                    raise RuntimeError(f"kicad-cli export {lbl} failed: {(res.stderr or res.stdout)[-200:].strip()}")

        gerb_files = sorted(p for p in gerb_dir.iterdir() if p.is_file())
        if not gerb_files or not any(p.suffix.lower() == ".drl" for p in gerb_files):
            raise RuntimeError("missing Gerber or Excellon drill (.drl) files")
        if not any("f_silk" in p.name.lower() and p.stat().st_size > 0 for p in gerb_files):
            raise RuntimeError("missing non-empty top silkscreen (F.SilkS) Gerber for PCBWay polarity verification")
        zip_path = stage_dir / f"{name}_gerbers.zip"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for gf in gerb_files:
                zf.write(gf, arcname=gf.name)

        bom_path = stage_dir / f"{name}_BOM.csv"
        bom_count, smt_refs = _write_bom(project_dir, bom_path)
        cpl_path = stage_dir / f"{name}_CPL.csv"
        cpl_count = _normalize_cpl(raw_pos, cpl_path, smt_refs)
        raw_pos.unlink(missing_ok=True)

        deliverables = [zip_path, bom_path, cpl_path, ipc_path]
        for p in deliverables:
            if not p.is_file() or p.stat().st_size == 0:
                raise RuntimeError(f"missing or empty deliverable: {p.name}")
        sums = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}" for p in deliverables]
        (stage_dir / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")

        fab_dir = project_dir / "board" / "fab"
        kicad_lib.atomic_swap_dir(stage_dir, fab_dir)
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise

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
