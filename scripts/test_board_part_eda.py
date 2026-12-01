#!/usr/bin/env python3
"""Offline tests for importing EasyEDA converter output into a KiCad project."""
from __future__ import annotations

import contextlib
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import board_description
import board_part_eda
import board_part_fetch
import kicad_sexp


CODE = "C51904508"
SECOND_CODE = "C2040"
SYMBOL = """(symbol "{name}"
  (pin_names (offset 0.508))
  (in_bom yes) (on_board yes)
  (property "Reference" "U" (id 0) (at 0 5.08 0) (effects (font (size 1.27 1.27))))
  (property "Value" "{name}" (id 1) (at 0 -5.08 0) (effects (font (size 1.27 1.27))))
  (property
    "Footprint" "eda:{footprint}" (id 2)
    (at 0 -7.62 0) (effects (font (size 1.27 1.27)) hide))
  (symbol "{name}_0_1"
    (rectangle (start -2.54 2.54) (end 2.54 -2.54)
      (stroke (width 0) (type default)) (fill (type background))))
  (symbol "{name}_1_1"
    (pin power_in line (at -5.08 0 0) (length 2.54)
      (name "{pin}" (effects (font (size 1.27 1.27))))
      (number "1" (effects (font (size 1.27 1.27))))))
  (symbol "{name}_2_1"
    (pin passive line (at 5.08 0 180) (length 2.54)
      (name "OUT (A)" (effects (font (size 1.27 1.27))))
      (number "A2" (effects (font (size 1.27 1.27)))))))
"""
FOOTPRINT = """(module easyeda2kicad:{name} (layer F.Cu) (tedit 5DC5F6A4)
  (attr smd)
  (fp_text reference REF** (at 0 -4) (layer F.SilkS)
    (effects (font (size 1 1) (thickness 0.15))))
  (fp_text value {name} (at 0 4) (layer F.Fab)
    (effects (font (size 1 1) (thickness 0.15))))
  (pad 1 smd rect (at 0 0) (size 0.45 0.6) (layers F.Cu F.Paste F.Mask))
  (pad A2 smd rect (at 0.8 0) (size 0.45 0.6) (layers F.Cu F.Paste F.Mask))
  (model "{model}"
    (offset (xyz 0.2 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 90))))
"""
STEP = (
    b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
    b"#1 = CARTESIAN_POINT('p1', (0.0, 0.0, 0.0));\n"
    b"#2 = CARTESIAN_POINT('p2', (1.0, 1.0, 3.0));\n"
    b"#3 = VERTEX_POINT('v1', #1);\n"
    b"#4 = VERTEX_POINT('v2', #2);\n"
    b"ENDSEC;\nEND-ISO-10303-21;\n"
)
FLAT_STEP = (
    b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
    b"#1 = CARTESIAN_POINT('p1', (0.0, 0.0, 0.0));\n"
    b"#2 = VERTEX_POINT('v1', #1);\n"
    b"ENDSEC;\nEND-ISO-10303-21;\n"
)
WRL = b"#VRML V2.0 utf8\n"


class PartEdaTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.board = self.root / "custom board"
        self.board.mkdir()
        base = pathlib.Path(__file__).resolve().parents[1] / "board" / "board.json"
        data = json.loads(base.read_text(encoding="utf-8"))
        data.update({
            "folder": "custom board",
            "kicad_project": "custom board/project.kicad_pro",
            "footprint_library": "custom board/local.pretty",
            "footprint_table": "custom board/fp-lib-table",
        })
        self.description = self.board / "description.json"
        self.description.write_text(json.dumps(data), encoding="utf-8")
        self.desc = board_description.load(self.description, root=self.root)
        self.sym_lib = self.board / "project.kicad_sym"
        self.pin = "VCC"
        self.model_suffixes = (".wrl", ".step")

    def _fake_export(self, command, **kwargs):
        if "upgrade" in command:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        code = command[2].split("=")[1]
        output = pathlib.Path(command[4])
        self.assertEqual(command, ["easyeda", "--full", f"--lcsc_id={code}", "--output", str(output), "--overwrite"])
        self.assertEqual(output.name, "eda")
        name, footprint = ("WS2812", "LED-SMD-4") if code == CODE else ("Connector", "HDR-2")
        symbol = SYMBOL.format(name=name, footprint=footprint, pin=self.pin)
        output.with_suffix(".kicad_sym").write_text(
            f"(kicad_symbol_lib (version 20211014) (generator easyeda2kicad)\n  {symbol})\n",
            encoding="utf-8",
        )
        fp_dir = output.with_suffix(".pretty")
        fp_dir.mkdir()
        models = output.with_suffix(".3dshapes")
        models.mkdir()
        (fp_dir / f"{footprint}.kicad_mod").write_text(
            FOOTPRINT.format(name=footprint, model=(models / f"{footprint}.wrl").as_posix()),
            encoding="utf-8",
        )
        for suffix in self.model_suffixes:
            (models / f"{footprint}{suffix}").write_bytes(STEP if suffix == ".step" else WRL)
        return subprocess.CompletedProcess(command, 0, stdout="EasyEDA exporter output", stderr="")

    def _import(self, codes=(CODE,), **kwargs):
        with mock.patch.object(board_part_eda.shutil, "which", return_value="easyeda") as which, \
                mock.patch.object(board_part_eda.subprocess, "run", side_effect=self._fake_export) as run:
            result = board_part_eda.fetch_eda_parts(codes, self.desc, **kwargs)
        which.assert_called_once_with("easyeda2kicad")
        easyeda_calls = [call for call in run.call_args_list if call.args and call.args[0] and call.args[0][0] == "easyeda"]
        self.assertEqual(len(easyeda_calls), len(codes))
        return result

    def _read(self, path):
        return kicad_sexp.parse(path.read_text(encoding="utf-8"))

    def test_import_creates_project_libraries_and_extracts_pins(self):
        [part] = self._import((" c51904508 ",))
        self.assertEqual(part["lcsc"], CODE)
        self.assertEqual(part["symbol_lib_id"], "project:WS2812")
        self.assertEqual(part["footprint_id"], "local:LED-SMD-4")
        self.assertEqual(part["model"], "${KIPRJMOD}/models/LED-SMD-4.step")
        self.assertEqual(part["model_status"], "ok")
        self.assertEqual(part["model_height_mm"], 3.0)
        self.assertEqual(part["qualification_state"], "candidate")
        self.assertEqual(part["pins"], [{"number": "1", "name": "VCC"}, {"number": "A2", "name": "OUT (A)"}])
        manifest = json.loads((self.desc.path("datasheets") / "eda_imports.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["parts"][CODE]["qualification_state"], "candidate")
        lib = self._read(self.sym_lib)
        self.assertEqual(kicad_sexp.child(lib, "version"), ["version", "20231120"])
        self.assertEqual(kicad_sexp.child(lib, "generator"), ["generator", "board-graph"])
        symbol = kicad_sexp.child(lib, "symbol")
        self.assertEqual(kicad_sexp.prop(symbol, "Footprint"), "local:LED-SMD-4")
        for filename, tag, name, uri in (
            ("sym-lib-table", "sym_lib_table", "project", "${KIPRJMOD}/project.kicad_sym"),
            ("fp-lib-table", "fp_lib_table", "local", "${KIPRJMOD}/local.pretty"),
        ):
            with self.subTest(filename=filename):
                table = self._read(self.board / filename)
                self.assertEqual(table[0], tag)
                [entry] = kicad_sexp.children(table, "lib")
                self.assertEqual(kicad_sexp.child(entry, "name"), ["name", name])
                self.assertEqual(kicad_sexp.child(entry, "type"), ["type", "KiCad"])
                self.assertEqual(kicad_sexp.child(entry, "uri"), ["uri", uri])
        fp = self._read(self.board / "local.pretty" / "LED-SMD-4.kicad_mod")
        model = kicad_sexp.child(fp, "model")
        self.assertEqual(model[1], part["model"])
        self.assertEqual(kicad_sexp.child(model, "offset"), ["offset", ["xyz", "0.2", "0", "0"]])
        self.assertEqual(kicad_sexp.child(model, "rotate"), ["rotate", ["xyz", "0", "0", "90"]])
        self.assertEqual((self.board / "models" / "LED-SMD-4.step").read_bytes(), STEP)
        self.assertFalse((self.board / "models" / "LED-SMD-4.wrl").exists())

    def test_merge_preserves_unrelated_entries_and_updates_in_place(self):
        other_symbol = '(symbol "Original" (symbol "Original_0_1"))'
        other_entry = '(lib (name "Other")(type "KiCad")(uri "${KIPRJMOD}/Other.kicad_sym")(options "")(descr "Keep"))'
        self.sym_lib.write_text(f'(kicad_symbol_lib (version 20231120) (generator "kicad")\n  {other_symbol}\n)\n',
                                encoding="utf-8")
        table = self.board / "sym-lib-table"
        table.write_text(f"(sym_lib_table (version 7)\n  {other_entry}\n)\n", encoding="utf-8")
        self._import((CODE, SECOND_CODE))
        before = {p: p.read_bytes() for p in self.board.rglob("*") if p.is_file()}
        self._import((CODE, SECOND_CODE))
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.pin = "VIN"
        with self.assertRaisesRegex(ValueError, "--overwrite"):
            self._import()
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        [updated] = self._import(overwrite=True)
        self.assertEqual(updated["pins"][0], {"number": "1", "name": "VIN"})
        symbols = kicad_sexp.children(self._read(self.sym_lib), "symbol")
        self.assertEqual([s[1] for s in symbols], ["Original", "WS2812", "Connector"])
        self.assertEqual([p["name"] for p in board_part_eda._pins(symbols[1])], ["VIN", "OUT (A)"])
        self.assertIn(other_symbol, self.sym_lib.read_text(encoding="utf-8"))
        self.assertIn(other_entry, table.read_text(encoding="utf-8"))

    def test_wrl_only_and_missing_model_are_rejected_cleanly(self):
        self.model_suffixes = (".wrl",)
        [part] = self._import()
        self.assertIsNone(part["model"])
        self.assertEqual(part["model_status"], "rejected_wrl_only")
        self.assertFalse((self.board / "models" / "LED-SMD-4.wrl").exists())
        self.model_suffixes = ()
        [part] = self._import((SECOND_CODE,))
        self.assertIsNone(part["model"])
        self.assertEqual(part["model_status"], "missing")
        self.assertIsNone(kicad_sexp.child(self._read(self.board / "local.pretty" / "HDR-2.kicad_mod"), "model"))

    def test_sanitizes_edge_cuts_and_zero_annular_pegs_and_rolls_back_on_failure(self):
        hazards_fp = (
            '(footprint "RJ45" (layer "F.Cu")\n'
            '  (fp_line (start 0 0) (end 10 0) (layer "Edge.Cuts") (width 0.25))\n'
            '  (pad "" thru_hole circle (at 5 5) (size 1.8 1.8) (drill 1.8) (layers "*.Cu" "*.Mask"))\n'
            ')\n'
        )
        tree = kicad_sexp.parse(hazards_fp)
        sanitizations, warnings = board_part_eda._sanitize_footprint_tree(tree)
        self.assertEqual(len(sanitizations), 2)
        self.assertTrue(any("Edge.Cuts" in s for s in sanitizations))
        self.assertTrue(any("np_thru_hole" in s for s in sanitizations))
        self.assertEqual(kicad_sexp.child(kicad_sexp.child(tree, "fp_line"), "layer"), ["layer", "F.Fab"])
        self.assertEqual(kicad_sexp.child(tree, "pad")[2], "np_thru_hole")

        # Second-part failure must leave project completely untouched (first part not published).
        def fail_second(command, **kwargs):
            if "upgrade" in command:
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
            if len(command) > 2 and SECOND_CODE in command[2]:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="boom")
            return self._fake_export(command, **kwargs)

        with mock.patch.object(board_part_eda.shutil, "which", return_value="easyeda"), \
                mock.patch.object(board_part_eda.subprocess, "run", side_effect=fail_second):
            with self.assertRaisesRegex(ValueError, SECOND_CODE):
                board_part_eda.fetch_eda_parts((CODE, SECOND_CODE), self.desc)
        self.assertFalse((self.board / "local.pretty" / "LED-SMD-4.kicad_mod").exists())
        self.assertFalse((self.board / "models" / "LED-SMD-4.step").exists())
        self.assertFalse(self.sym_lib.exists())

    def test_cli_accepts_multiple_codes_and_board_description(self):
        output = io.StringIO()
        with mock.patch.object(board_part_eda.tool_paths, "project_root", return_value=self.root), \
                mock.patch.object(board_part_eda.shutil, "which", return_value="easyeda"), \
                mock.patch.object(board_part_eda.subprocess, "run", side_effect=self._fake_export), \
                contextlib.redirect_stdout(output):
            status = board_part_eda.main([
                "--lcsc", CODE, "--lcsc", SECOND_CODE, "--json", "--overwrite",
                "--board-description", str(self.description.relative_to(self.root)),
            ])
        self.assertEqual(status, 0)
        self.assertEqual([part["lcsc"] for part in json.loads(output.getvalue())], [CODE, SECOND_CODE])

    def test_converter_discovery_uses_python_directories_and_has_install_hint(self):
        ipc_python = self.root / "ipc" / "python"
        with mock.patch.dict(board_part_eda.os.environ, {"KICAD_IPC_PYTHON": str(ipc_python)}), \
                mock.patch.object(board_part_eda.shutil, "which", side_effect=[None, None, "ipc/easyeda"]) as which:
            self.assertEqual(board_part_eda._find_converter(), "ipc/easyeda")
        self.assertEqual(which.call_args_list, [
            mock.call("easyeda2kicad"),
            mock.call("easyeda2kicad", path=str(pathlib.Path(sys.executable).parent)),
            mock.call("easyeda2kicad", path=str(ipc_python.parent)),
        ])
        with mock.patch.object(board_part_eda.shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "pip install easyeda2kicad==1.0.1"):
                board_part_eda.fetch_eda_parts([CODE], self.desc)

    def test_part_fetch_forwards_eda_and_reports_it_with_rendered_datasheets(self):
        record = {"part": CODE, "listed_manufacturer": "Maker", "listed_mpn": "WS2812",
                  "class": "Basic", "stock": 320, "unit_price_usd": 0.14, "package": "SMD"}
        imported = {"lcsc": CODE, "symbol_lib_id": "project:WS2812", "footprint_id": "local:LED-SMD-4",
                    "model": "${KIPRJMOD}/models/LED-SMD-4.step", "pins": []}
        for flags in (["--eda"], ["--eda", "--json"], ["--json"]):
            output = io.StringIO()
            want_eda = "--eda" in flags
            with self.subTest(flags=flags), mock.patch.object(board_part_fetch, "ROOT", self.root), \
                    mock.patch.object(board_part_fetch, "fetch_lcsc_detail", return_value=record), \
                    mock.patch.object(board_part_fetch, "fetch_datasheet", return_value="WS2812.pdf"), \
                    mock.patch.object(board_part_fetch, "render_datasheet", return_value={"pages": ["WS2812_p-1.png"]}) as render, \
                    mock.patch.object(board_part_eda, "fetch_eda_parts", return_value=[imported]) as fetch, \
                    contextlib.redirect_stdout(output):
                self.assertEqual(board_part_fetch.main([
                    "--lcsc", CODE, "--render", "--board-description", str(self.description), *flags,
                ]), 0)
                render.assert_called_once()
                if want_eda:
                    fetch.assert_called_once_with([CODE], mock.ANY)
                    self.assertEqual(fetch.call_args.args[1].file, self.description)
                else:
                    fetch.assert_not_called()
                if "--json" in flags:
                    self.assertEqual(json.loads(output.getvalue()).get("eda"), [imported] if want_eda else None)
                else:
                    self.assertIn("rendered=1p", output.getvalue())
                    self.assertIn(board_part_eda.format_part(imported), output.getvalue())

    def test_negative_z_step_is_kept_and_aligned_from_wrl_including_rotation_and_fallbacks(self):
        def make_box_step(xs, ys, zs) -> bytes:
            pts = [(x, y, z) for x in xs for y in ys for z in zs]
            lines = ["ISO-10303-21;", "HEADER;", "ENDSEC;", "DATA;"]
            for i, (x, y, z) in enumerate(pts, 1):
                lines.append(f"#{i} = CARTESIAN_POINT('p{i}', ({x}, {y}, {z}));")
            for i in range(1, len(pts) + 1):
                lines.append(f"#{100 + i} = VERTEX_POINT('v{i}', #{i});")
            lines += ["ENDSEC;", "END-ISO-10303-21;"]
            return ("\n".join(lines) + "\n").encode("utf-8")

        def make_box_wrl(xs, ys, zs) -> bytes:
            pts = [f"{x / 2.54:.6f} {y / 2.54:.6f} {z / 2.54:.6f}" for x in xs for y in ys for z in zs]
            return f"#VRML V2.0 utf8\nShape {{ geometry IndexedFaceSet {{ coord Coordinate {{ point [ {', '.join(pts)} ] }} }} }}\n".encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            # 1. Recessed -Z STEP (C3000212-like) aligned from WRL
            step = d / "rj45.step"
            wrl = d / "rj45.wrl"
            step.write_bytes(make_box_step((-8.8, 8.8), (-6.675, 6.675), (-11.55, 0.0)))
            wrl.write_bytes(make_box_wrl((-8.8, 8.8), (-12.875, 0.175), (-2.7, 8.65)))
            fp = d / "rj45.kicad_mod"
            fp.write_text(
                '(footprint "rj45" (layer "F.Cu")\n'
                '  (model "/tmp/rj45.wrl"\n'
                '    (offset\n      (xyz 0 0 0)\n    )\n'
                '    (scale\n      (xyz 1 1 1)\n    )\n'
                '    (rotate\n      (xyz 0 0 0)\n    )\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            fp_text, chosen, status, height, offset, san, warns = board_part_eda._prepare_footprint(fp, d)
            self.assertEqual(chosen, step)
            self.assertEqual(status, "ok")
            self.assertEqual(height, 8.75)
            self.assertEqual(offset, [0.0, -6.35, 8.75])
            self.assertEqual(warns, [])
            self.assertTrue(any("aligned STEP 3D model offset" in s for s in san))
            parsed_model = kicad_sexp.child(kicad_sexp.parse(fp_text), "model")
            self.assertEqual(kicad_sexp.child(parsed_model, "offset"), ["offset", ["xyz", "0", "-6.35", "8.75"]])

            # 2. Rotated footprint (rotate Z=180, C165948-like): offset must be in post-rotation space
            step_rot = d / "usbc.step"
            wrl_rot = d / "usbc.wrl"
            step_rot.write_bytes(make_box_step((-4.47, 4.47), (-5.3, 2.6), (-0.85, 3.251)))
            wrl_rot.write_bytes(make_box_wrl((-4.47, 4.47), (-5.05, 2.85), (-0.85, 3.251)))
            fp_rot = d / "usbc.kicad_mod"
            fp_rot.write_text(
                '(footprint "usbc" (layer "F.Cu")\n'
                '  (model "/tmp/usbc.wrl" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 180)))\n'
                ')\n',
                encoding="utf-8",
            )
            _, chosen_r, status_r, height_r, offset_r, _, warns_r = board_part_eda._prepare_footprint(fp_rot, d)
            self.assertEqual(chosen_r, step_rot)
            self.assertEqual(status_r, "ok")
            self.assertEqual(height_r, 3.25)
            self.assertEqual(offset_r, [0.0, -0.25, 0.0])
            self.assertEqual(warns_r, [])

            # 3. Span mismatch between STEP and WRL: keep STEP, do not apply bogus offset, emit warning
            wrl_bad = d / "mismatch.wrl"
            step_bad = d / "mismatch.step"
            step_bad.write_bytes(make_box_step((-10, 10), (-2, 2), (0, 5)))
            wrl_bad.write_bytes(make_box_wrl((-2, 2), (-10, 10), (0, 5)))
            chosen_m, status_m, _, offset_m, changed_m, warns_m = board_part_eda._validate_and_align_model(
                step_bad, models_dir=d, reference="mismatch.wrl", existing_offset=(0.0, 0.0, 0.0)
            )
            self.assertEqual(chosen_m, step_bad)
            self.assertEqual(status_m, "ok")
            self.assertFalse(changed_m)
            self.assertEqual(offset_m, (0.0, 0.0, 0.0))
            self.assertTrue(any("bounding boxes differ" in w for w in warns_m))

            # 4. Truly flat STEP is still rejected; -Z STEP with no WRL is kept with warning
            flat = d / "flat.step"
            flat.write_bytes(FLAT_STEP)
            chosen_f, status_f, _, _, _, _ = board_part_eda._validate_and_align_model(flat)
            self.assertIsNone(chosen_f)
            self.assertEqual(status_f, "rejected_flat_or_unmeasurable")

            neg_only = d / "neg_only.step"
            neg_only.write_bytes(make_box_step((-5, 5), (-5, 5), (-4, 0)))
            chosen_n, status_n, height_n, _, _, warns_n = board_part_eda._validate_and_align_model(neg_only)
            self.assertEqual(chosen_n, neg_only)
            self.assertEqual(status_n, "ok")
            self.assertEqual(height_n, 0.0)
            self.assertTrue(any("without WRL alignment" in w for w in warns_n))


if __name__ == "__main__":
    unittest.main()
