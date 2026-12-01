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

BOARD_ZONES = """
  (zone (net 1) (net_name "/SIG") (layer "F.Cu") (name "smoke pour") (hatch edge 0.5)
    (connect_pads (clearance 0.2)) (min_thickness 0.25) (fill yes)
    (polygon (pts (xy 2 2) (xy 15 2) (xy 15 10) (xy 2 10))))
  (zone (net 0) (net_name "") (layer "F.Cu") (name "smoke keepout") (hatch edge 0.5)
    (connect_pads (clearance 0)) (min_thickness 0.25)
    (keepout (tracks not_allowed) (vias not_allowed) (copperpour not_allowed))
    (polygon (pts (xy 5 5) (xy 10 5) (xy 10 8) (xy 5 8))))
"""


def _probe_cli() -> None:
    cli = str(kicad_install.KICAD_CLI)
    print(f"KICAD_CLI={cli}", flush=True)
    for args in (["--version"], ["api-server", "--help"]):
        res = subprocess.run([cli, *args], capture_output=True, text=True, check=False)
        print(f"$ {cli} {' '.join(args)} (rc={res.returncode})\n{res.stdout}{res.stderr}", flush=True)
        if args[0] == "api-server" and res.returncode != 0:
            top = subprocess.run([cli, "--help"], capture_output=True, text=True, check=False)
            print(f"$ {cli} --help (rc={top.returncode})\n{top.stdout}{top.stderr}", flush=True)
            raise SystemExit(f"kicad-cli api-server unavailable (rc={res.returncode})")


def _check_file_helpers(pcb: pathlib.Path, out_dir: pathlib.Path) -> None:
    import board_sync_models
    import kicad_sexp
    import render_board_views

    stripped = out_dir / "stripped.kicad_pcb"
    if render_board_views.strip_zones(pcb, stripped) or stripped.exists():
        raise SystemExit("strip_zones should return False and leave no output for a 0-zone board")

    with_zones = out_dir / "with_zones.kicad_pcb"
    with_zones.write_text(MINIMAL_PCB.rstrip()[:-1] + BOARD_ZONES + ")\n", encoding="utf-8")
    if not render_board_views.strip_zones(with_zones, stripped) or not stripped.is_file():
        raise SystemExit("strip_zones should write a stripped board when a copper pour is present")
    zones = kicad_sexp.children(kicad_sexp.parse(stripped.read_text(encoding="utf-8")), "zone")
    if len(zones) != 1 or not kicad_sexp.child(zones[0], "keepout"):
        raise SystemExit("strip_zones should remove the copper pour and preserve the keepout")

    model_copy = out_dir / "models.kicad_pcb"
    shutil.copyfile(pcb, model_copy)
    board_sync_models.apply_models_pure_python(
        model_copy, [{"ref": "R1", "model_path": "${KIPRJMOD}/models/R0603.step"}],
    )
    if "R0603.step" not in model_copy.read_text(encoding="utf-8"):
        raise SystemExit("board_sync_models.apply_models_pure_python did not attach model")

    # Verify legacy EasyEDA footprint -> sanitize + kicad-cli upgrade -> IPC save yields 0 guard/view diffs.
    _check_easyeda_upgrade_and_views(out_dir)
    # Verify zoned fabrication archive export with deterministic normalized ZIP timestamps.
    _check_zoned_fabrication_export(with_zones, out_dir)


def _check_easyeda_upgrade_and_views(out_dir: pathlib.Path) -> None:
    import board_graph_actions
    import board_part_eda
    import kicad_footprints_to_library as fp_fmt
    import kicad_sexp
    import kicad_upgrade
    import routing_guard

    pretty = out_dir / "easyeda.pretty"
    pretty.mkdir(exist_ok=True)
    raw_fp = """(footprint "J1_LEGACY" (layer "F.Cu") (tedit 5DC5F6A4)
  (attr smd)
  (fp_text reference "REF**" (at 0 -4) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
  (fp_text value "J1_LEGACY" (at 0 4) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
  (fp_text user "%R" (at 0 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
  (property "LCSC Part" "C3000212" (hide yes))
  (fp_line (start -2 0) (end 2 0) (layer "Edge.Cuts") (width 0.25))
  (pad "1" smd rect (at -1 0) (size 0.8 1.2) (layers "F.Cu" "F.Paste" "F.Mask"))
  (pad "" thru_hole circle (at 2 0) (size 1.5 1.5) (drill 1.5) (layers "*.Cu" "*.Mask"))
)
"""
    tree = kicad_sexp.parse(raw_fp)
    sanitizations, _ = board_part_eda._sanitize_footprint_tree(tree)
    if len(sanitizations) != 2:
        raise SystemExit(f"expected 2 EasyEDA sanitizations, got {sanitizations}")
    (pretty / "J1_LEGACY.kicad_mod").write_text(fp_fmt._format_sexp(tree) + "\n", encoding="utf-8")
    kicad_upgrade.upgrade_footprint_library(pretty)
    upgraded_fp = kicad_sexp.parse((pretty / "J1_LEGACY.kicad_mod").read_text(encoding="utf-8"))
    pcb_tree = kicad_sexp.parse(MINIMAL_PCB)
    fp_node = ["footprint", "easyeda:J1_LEGACY", ["at", "15", "15"], *[c for c in upgraded_fp[2:] if not (isinstance(c, list) and c and c[0] in ("version", "generator", "generator_version"))]]
    pcb_tree.append(fp_node)
    easy_pcb = out_dir / "easyeda.kicad_pcb"
    easy_pro = out_dir / "easyeda.kicad_pro"
    easy_pro.write_text(MINIMAL_PRO, encoding="utf-8")
    easy_pcb.write_text(fp_fmt._format_sexp(pcb_tree) + "\n", encoding="utf-8")
    kicad_upgrade.upgrade_pcb(easy_pcb)
    before = easy_pcb.read_text(encoding="utf-8")
    proc, sock = editor_step_kicad.open_editor(easy_pcb)
    try:
        editor_step_kicad.editor_board(sock, save=True)
    finally:
        editor_step_kicad.close_editor(proc)
    after = easy_pcb.read_text(encoding="utf-8")
    diff = routing_guard.guard(before, after)
    if diff:
        raise SystemExit(f"easyeda upgraded PCB failed routing_guard after IPC save: {diff}")
    for name, (view_fn, _) in board_graph_actions.VIEWS.items():
        if view_fn(before) != view_fn(after):
            raise SystemExit(f"view {name} changed after IPC save on upgraded EasyEDA PCB")


def _check_zoned_fabrication_export(zoned_pcb: pathlib.Path, out_dir: pathlib.Path) -> None:
    import zipfile

    fab_dir = out_dir / "fab"
    res = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "kicad_generate_fabrication_archive.py"),
         "--board", str(zoned_pcb), "--production", str(fab_dir), "--base-name", "smoke"],
        capture_output=True, text=True, check=False,
    )
    if res.returncode != 0:
        raise SystemExit(f"kicad_generate_fabrication_archive.py failed (rc={res.returncode}):\n{res.stdout}{res.stderr}")
    zips = sorted(fab_dir.rglob("*.zip"))
    if not zips:
        raise SystemExit("fabrication archive did not create a ZIP")
    with zipfile.ZipFile(zips[0]) as zf:
        for info in zf.infolist():
            if info.date_time != (2020, 1, 1, 0, 0, 0):
                raise SystemExit(f"non-deterministic ZIP timestamp on {info.filename}: {info.date_time}")


def main() -> int:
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

        proc, socket = editor_step_kicad.open_editor(pcb)
        try:
            idle_err = editor_step_kicad.not_idle(proc, socket, pcb)
            if idle_err:
                raise SystemExit(f"not_idle failed: {idle_err}")

            # KiCad enables mandatory courtyard layers when it loads the hand-written fixture.
            editor_step_kicad.editor_board(socket, save=True)
            shutil.copyfile(pcb, before_copy)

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
                ("kicad_route_quality.py", [sys.executable, str(SCRIPTS_DIR / "kicad_route_quality.py"), "--board", str(pcb)]),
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
                [sys.executable, str(TOOLS_KICAD / "check_track_craft.py"), str(pcb)],
                capture_output=True, text=True, check=False,
            )
            if craft.returncode not in (0, 1) or "Traceback" in craft.stderr:
                raise SystemExit(f"check_track_craft.py crashed (rc={craft.returncode}):\n{craft.stdout}{craft.stderr}")

            done, proc, socket = editor_step_kicad.put_back(pcb, before_copy, proc, socket)
            print(f"put_back result: {done}", flush=True)
            if not all(done.get(key) for key in ("file_same_as_copy", "copper_same", "items_same")):
                raise SystemExit("put_back did not restore headless board")
        finally:
            editor_step_kicad.close_editor(proc)
        sock_file = pathlib.Path(socket.removeprefix("ipc://"))
        if sock_file.exists():
            raise SystemExit(f"close_editor left stale socket behind: {sock_file}")

        _check_file_helpers(pcb, out_dir)
    print(json.dumps({"ok": True, "smoke": "headless_ipc_kicad11"}), flush=True)
    print("HEADLESS_IPC_SMOKE_OK", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
