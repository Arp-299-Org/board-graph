#!/usr/bin/env python3
"""Live KiCad 11 nightly headless IPC (`kicad-cli api-server`) smoke test without Xvfb."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
TOOLS_KICAD = ROOT / "tools" / "kicad"
for _p in (str(SCRIPTS_DIR), str(TOOLS_KICAD)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import editor_step_kicad  # noqa: E402
import kicad_install  # noqa: E402


MINIMAL_PCB = """(kicad_pcb
  (version 20241229)
  (generator "board-graph-smoke")
  (generator_version "1.0")
  (general (thickness 1.6) (legacy_teardrops no))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (2 "B.Cu" signal)
    (36 "B.SilkS" user "B.Silkscreen")
    (37 "F.SilkS" user "F.Silkscreen")
    (38 "B.Mask" user)
    (39 "F.Mask" user)
    (44 "Edge.Cuts" user)
    (48 "B.Fab" user)
    (49 "F.Fab" user)
  )
  (setup
    (pad_to_mask_clearance 0)
    (allow_soldermask_bridges_in_footprints no)
  )
  (net 0 "")
  (net 1 "/SIG")
  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.15) (type default)) (fill no) (layer "Edge.Cuts"))
  (footprint "Resistor_SMD:R_0603_1608Metric"
    (layer "F.Cu")
    (at 10 15)
    (property "Reference" "R1" (at 0 -1.5 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (property "Value" "10k" (at 0 1.5 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    (pad "1" smd roundrect (at 0 0) (size 0.9 0.95) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25) (net 1 "/SIG"))
  )
  (footprint "Resistor_SMD:R_0603_1608Metric"
    (layer "F.Cu")
    (at 25 15)
    (property "Reference" "R2" (at 0 -1.5 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
    (property "Value" "10k" (at 0 1.5 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
    (pad "1" smd roundrect (at 0 0) (size 0.9 0.95) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25) (net 1 "/SIG"))
  )
)
"""

MINIMAL_PRO = json.dumps({"meta": {"filename": "smoke.kicad_pro", "version": 1}})


def _probe_cli() -> None:
    cli = str(kicad_install.KICAD_CLI)
    print(f"KICAD_CLI={cli} headless={kicad_install.headless_ipc_enabled()}", flush=True)
    for args in (["--version"], ["api-server", "--help"]):
        res = subprocess.run([cli, *args], capture_output=True, text=True, check=False)
        print(f"$ {cli} {' '.join(args)} (rc={res.returncode})\n{res.stdout}{res.stderr}", flush=True)
        if args[0] == "api-server" and res.returncode != 0:
            top = subprocess.run([cli, "--help"], capture_output=True, text=True, check=False)
            print(f"$ {cli} --help (rc={top.returncode})\n{top.stdout}{top.stderr}", flush=True)
            raise SystemExit(f"kicad-cli api-server unavailable (rc={res.returncode})")


def main() -> int:
    os.environ["BOARD_GRAPH_HEADLESS_IPC"] = "1"
    _probe_cli()
    with tempfile.TemporaryDirectory(prefix="bg-headless-smoke-") as tmp:
        root = pathlib.Path(tmp)
        pcb = root / "smoke.kicad_pcb"
        pro = root / "smoke.kicad_pro"
        out_dir = root / "out"
        out_dir.mkdir()
        pcb.write_text(MINIMAL_PCB, encoding="utf-8")
        pro.write_text(MINIMAL_PRO, encoding="utf-8")
        before_copy = out_dir / "before.kicad_pcb"
        shutil.copyfile(pcb, before_copy)

        proc, socket = editor_step_kicad.open_editor(pcb)
        try:
            idle_err = editor_step_kicad.not_idle(proc, socket, pcb)
            if idle_err:
                raise SystemExit(f"not_idle failed: {idle_err}")

            lay = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "kicad_lay.py"), "--socket", socket,
                 "route", "R1.1", "R2.1", "--net", "/SIG", "--layer", "F.Cu", "--width", "0.25"],
                capture_output=True, text=True, check=False,
            )
            print(f"$ kicad_lay.py route (rc={lay.returncode})\n{lay.stdout}{lay.stderr}", flush=True)
            if lay.returncode != 0 or not json.loads(lay.stdout).get("ok"):
                raise SystemExit("kicad_lay.py headless route failed")

            listed = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "kicad_edit.py"), "--socket", socket,
                 "list", "--net", "/SIG"],
                capture_output=True, text=True, check=False,
            )
            print(f"$ kicad_edit.py list (rc={listed.returncode})\n{listed.stdout}{listed.stderr}", flush=True)
            list_data = json.loads(listed.stdout)
            if listed.returncode != 0 or not list_data.get("ok") or not list_data.get("items"):
                raise SystemExit("kicad_edit.py headless list failed")

            pics = editor_step_kicad.layer_pictures(socket, proc.pid, out_dir, "after", pcb.stem)
            for pic in pics:
                if not pic.is_file() or not pic.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"):
                    raise SystemExit(f"invalid headless render PNG: {pic}")
            print(f"rendered {len(pics)} headless PNGs: {[p.name for p in pics]}", flush=True)

            look = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "kicad_render_look.py"), "--socket", socket, "--out", str(out_dir / "look")],
                capture_output=True, text=True, check=False,
            )
            print(f"$ kicad_render_look.py (rc={look.returncode})\n{look.stdout}{look.stderr}", flush=True)
            look_lines = [ln.strip() for ln in look.stdout.splitlines() if ln.strip()]
            if look.returncode != 0 or not look_lines or not all(pathlib.Path(p).is_file() for p in look_lines):
                raise SystemExit("kicad_render_look.py failed")

            refill = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "kicad_refill_zones.py"), "--project", str(root), "--socket", socket],
                capture_output=True, text=True, check=False,
            )
            print(f"$ kicad_refill_zones.py (rc={refill.returncode})\n{refill.stdout}{refill.stderr}", flush=True)
            if refill.returncode != 0 or "status=refilled" not in refill.stdout:
                raise SystemExit("kicad_refill_zones.py headless refill failed")

            editor_step_kicad.editor_board(socket, save=True)

            # Verify migrated Milestone B & C pure-Python scripts on the saved routed board (zero SWIG pcbnew).
            conn_json = out_dir / "conn.json"
            conn = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "kicad_check_connection.py"),
                 str(pcb), "R1.1", "R2.1", "/SIG", str(conn_json)],
                capture_output=True, text=True, check=False,
            )
            if conn.returncode != 0 or not json.loads(conn_json.read_text(encoding="utf-8")).get("connected"):
                raise SystemExit(f"kicad_check_connection.py failed: {conn.stdout}{conn.stderr}")

            for label, cmd in (
                ("kicad_route_quality.py", [sys.executable, str(SCRIPTS_DIR / "kicad_route_quality.py"), "--offline", str(pcb)]),
                ("kicad_route_elegance.py", [sys.executable, str(SCRIPTS_DIR / "kicad_route_elegance.py"), "--board", str(pcb)]),
                ("kicad_report_pad_mask.py", [sys.executable, str(SCRIPTS_DIR / "kicad_report_pad_mask.py"), "--board", str(pcb), "--json", str(out_dir / "mask.json")]),
                ("kicad_report_thermal_relief.py", [sys.executable, str(SCRIPTS_DIR / "kicad_report_thermal_relief.py"), "--board", str(pcb), "--json", str(out_dir / "thermal.json")]),
                ("kicad_generate_jlc_source_files.py", [sys.executable, str(SCRIPTS_DIR / "kicad_generate_jlc_source_files.py"), "--board", str(pcb), "--production", str(out_dir / "prod"), "--base-name", "smoke"]),
            ):
                res = subprocess.run(cmd, capture_output=True, text=True, check=False)
                if res.returncode != 0:
                    raise SystemExit(f"{label} failed (rc={res.returncode}):\n{res.stdout}{res.stderr}")
            if not (out_dir / "prod" / "smoke_bom.csv").is_file():
                raise SystemExit("kicad_generate_jlc_source_files.py did not write smoke_bom.csv")

            craft = subprocess.run(
                [sys.executable, str(TOOLS_KICAD_DIR / "check_track_craft.py"), "--board", str(pcb)],
                capture_output=True, text=True, check=False,
            )
            if craft.returncode not in (0, 1) or "Traceback" in craft.stderr:
                raise SystemExit(f"check_track_craft.py crashed (rc={craft.returncode}):\n{craft.stdout}{craft.stderr}")

            done, proc, socket = editor_step_kicad.put_back(pcb, before_copy, proc, socket)
            print(f"put_back result: {done}", flush=True)
            if not done.get("copper_same"):
                raise SystemExit("put_back did not restore headless board")
        finally:
            editor_step_kicad.close_editor(proc)

        import board_placement_snapshot  # noqa: E402
        import board_sync_models  # noqa: E402
        import render_board_views  # noqa: E402
        stripped = out_dir / "stripped.kicad_pcb"
        if not render_board_views.strip_zones(pcb, stripped) or not stripped.is_file():
            raise SystemExit("render_board_views.strip_zones failed")
        if not board_placement_snapshot.normalize_pcb(pcb):
            raise SystemExit("board_placement_snapshot.normalize_pcb headless failed")
        board_sync_models.apply_models_pure_python(stripped, [{"ref": "R1", "model_path": "${KIPRJMOD}/models/R0603.step"}])
        if "R0603.step" not in stripped.read_text(encoding="utf-8"):
            raise SystemExit("board_sync_models.apply_models_pure_python did not attach model")
    print("HEADLESS_IPC_SMOKE_OK", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
